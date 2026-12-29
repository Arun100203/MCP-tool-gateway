"""A small, safe interpreter for the Python subset used by `action=code`.

The model writes a short script that calls tools and filters their results, so only the final answer enters its
context. The script is untrusted: a prompt injection in a tool result may have shaped it. It is therefore never
compiled or passed to exec/eval. It is parsed to a syntax tree and walked here, and anything not listed below is an
error. There is no import, no attribute access (only calls to the listed methods), no function or class definition,
and no way to name a Python object other than the plain JSON-like values the script builds itself.

Limits: steps, wall-clock time, size of any value, nesting depth, integer size, and output size.
"""

from __future__ import annotations

import ast
import math
import operator
import re
import time
from collections.abc import Callable, Iterable
from typing import Any

MAX_CODE_CHARS = 8000
MAX_DEPTH = 60
MAX_INT_BITS = 64  # also keeps integers with equal hashes rare, so sets and dicts cannot be made slow
MAX_ROUND_DIGITS = 30
MAX_LOOP_ITEMS = 100_000
MAX_VALUE_SIZE = 500_000  # characters in one string, or items in one collection


class SandboxError(Exception):
    """The script is invalid, broke a limit or failed. The message is safe to show to the model."""


class _Break(Exception):  # noqa: N818 - control flow
    pass


class _Continue(Exception):  # noqa: N818 - control flow
    pass


_BIN: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
}
_CMP: dict[type, Callable[[Any, Any], Any]] = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt,
    ast.GtE: operator.ge, ast.Is: operator.is_, ast.IsNot: operator.is_not,
    ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
}
_UNARY: dict[type, Callable[[Any], Any]] = {ast.Not: operator.not_, ast.USub: operator.neg, ast.UAdd: operator.pos}

# Methods by receiver type. None of them runs caller-supplied code or returns anything but plain values.
_METHODS: dict[type, frozenset[str]] = {
    str: frozenset({"lower", "upper", "strip", "lstrip", "rstrip", "split", "splitlines", "startswith", "endswith",
                    "replace", "join", "find", "count", "title", "isdigit", "removeprefix", "removesuffix"}),
    list: frozenset({"append", "extend", "index", "count", "copy", "pop", "insert", "reverse"}),
    dict: frozenset({"get", "keys", "values", "items", "setdefault", "copy", "pop", "update"}),
    set: frozenset({"add", "discard", "union", "intersection", "difference"}),
}
_PLAIN = (str, int, float, bool, type(None), list, dict, set, tuple)
_FORMAT_SPEC = re.compile(r"^[<>^]?\d{0,3}(,)?(\.\d{1,2})?[dfs%]?$")


class Sandbox:
    """Runs one script. `functions` are host functions the script may call by name (e.g. `call`)."""

    def __init__(self, functions: dict[str, Callable[..., Any]], *, max_steps: int = 200_000,
                 deadline: float | None = None, max_output_chars: int = 200_000) -> None:
        self.functions = functions
        self.max_steps = max_steps
        self.deadline = deadline
        self.max_output_chars = max_output_chars
        self.steps = 0
        self.depth = 0
        self.output: list[Any] = []
        self._out_chars = 0
        self.vars: dict[str, Any] = {}
        self._builtins: dict[str, Callable[..., Any]] = {
            "len": len, "str": self._str, "int": self._int, "float": float, "bool": bool, "abs": abs,
            "round": self._round,
            "range": self._range, "list": self._list, "dict": self._dict, "set": lambda x=(): set(self._iter(x)),
            "sum": lambda x, start=0: self._sum(x, start), "any": lambda x: any(self._iter(x)),
            "all": lambda x: all(self._iter(x)), "min": self._min, "max": self._max,
            "enumerate": lambda x, start=0: list(enumerate(self._iter(x), start)),
            "zip": lambda *xs: list(zip(*[self._iter(x) for x in xs], strict=False)),
            "sorted": self._sorted, "reversed": lambda x: self._iter(x)[::-1], "print": self._print,
        }

    # ------------------------------------------------------------------ entry point
    def run(self, code: str) -> Any:
        """Execute the script. Returns printed values, or the value of a final bare expression."""
        if len(code) > MAX_CODE_CHARS:
            raise SandboxError(f"code is limited to {MAX_CODE_CHARS} characters")
        try:
            tree = ast.parse(code)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
            line = getattr(e, "lineno", None)
            raise SandboxError(f"syntax error{f' on line {line}' if line else ''}: {getattr(e, 'msg', e)}") from None
        last: Any = None
        node: ast.stmt | None = None
        try:
            for node in tree.body:
                last = None
                if isinstance(node, ast.Expr):
                    last = self._eval(node.value)
                else:
                    self._stmt(node)
        except SandboxError as e:
            raise SandboxError(self._at(node, str(e))) from None
        except (_Break, _Continue):
            raise SandboxError(self._at(node, "break/continue outside a loop")) from None
        except RecursionError:
            raise SandboxError(self._at(node, "code or data is nested too deeply")) from None
        except (TypeError, ValueError, KeyError, IndexError, ZeroDivisionError, AttributeError, OverflowError) as e:
            raise SandboxError(self._at(node, f"{type(e).__name__}: {str(e)[:200]}")) from None
        if last is not None:
            self._print(last)
        return self.output[0] if len(self.output) == 1 else self.output

    @staticmethod
    def _at(node: ast.stmt | None, msg: str) -> str:
        return f"line {node.lineno}: {msg}" if node is not None else msg

    # ------------------------------------------------------------------ limits
    def _tick(self, n: int = 1) -> None:
        self.steps += n
        if self.steps > self.max_steps:
            raise SandboxError(f"too many steps (limit {self.max_steps})")
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise SandboxError("time limit exceeded")

    def _check(self, v: Any) -> Any:
        """Every value a script creates passes here: plain types only, bounded in size."""
        if isinstance(v, bool) or v is None or isinstance(v, float):
            return v
        if isinstance(v, int):
            if v.bit_length() > MAX_INT_BITS:
                raise SandboxError("number is too large")
            return v
        if not isinstance(v, _PLAIN):
            raise SandboxError(f"values of type {type(v).__name__} are not supported")
        if len(v) > MAX_VALUE_SIZE:
            raise SandboxError("value is too large")
        if isinstance(v, tuple):
            self._check_tuple(v)
        return v

    def _new(self, v: Any) -> Any:
        """Charge steps for a freshly built value, so the step limit also bounds the total memory allocated."""
        self._check(v)
        if isinstance(v, (str, list, tuple, dict, set)):
            self._tick(len(v) // (100 if isinstance(v, str) else 10))  # an item takes far more memory than a character
        return v

    def _check_tuple(self, v: tuple[Any, ...]) -> None:
        """Hashing a tuple walks everything nested in it; sharing (a = (a, a)) would make that exponential."""
        n, stack = 0, [v]
        while stack:
            t = stack.pop()
            n += len(t)
            if n > 10_000:
                raise SandboxError("tuple is too large")
            stack.extend(x for x in t if isinstance(x, tuple))
        self._tick(n // 100)

    def _charge_compare(self, v: Any, times: int = 1) -> None:
        """Comparing nested or long values costs their full (unshared) size, for every item compared with."""
        if isinstance(v, (str, list, tuple, dict, set)):
            self._tick((self._weigh(v) // 100) * (times // 100 + 1))

    def _iter(self, v: Any) -> list[Any]:
        if isinstance(v, (str, list, tuple, dict, set)):
            self._tick(len(v) // 10)
            return list(v)
        raise SandboxError(f"{type(v).__name__} is not iterable")

    # ------------------------------------------------------------------ builtins that need care
    def _str(self, v: Any = "") -> str:
        self._tick(self._weigh(v) // 100)
        return str(v)

    def _weigh(self, v: Any) -> int:
        """Approximate rendered size, so that converting a shared, nested value to text cannot blow up memory."""
        total, stack = 0, [v]
        while stack:
            x = stack.pop()
            total += len(x) if isinstance(x, str) else 8
            if isinstance(x, dict):
                stack.extend(x.keys())
                stack.extend(x.values())
            elif isinstance(x, (list, tuple, set)):
                stack.extend(x)
            if total > MAX_VALUE_SIZE or len(stack) > MAX_VALUE_SIZE:
                raise SandboxError("value is too large")
        return total

    @staticmethod
    def _int(v: Any = 0) -> int:
        if isinstance(v, str) and len(v) > 80:
            raise SandboxError("number is too long")
        return int(v)

    @staticmethod
    def _round(v: Any, digits: Any = None) -> Any:
        """round(1, -10**8) would compute 10**(10**8) inside one uninterruptible call."""
        if digits is not None and (not isinstance(digits, int) or abs(digits) > MAX_ROUND_DIGITS):
            raise SandboxError(f"round() accepts at most {MAX_ROUND_DIGITS} digits")
        return round(v, digits)

    def _list(self, v: Any = ()) -> list[Any]:
        return self._iter(v)

    def _dict(self, v: Any = (), **kw: Any) -> dict[Any, Any]:
        self._iter(v)
        return dict(v, **kw)

    def _range(self, *a: Any) -> list[int]:
        r = range(*a)
        if len(r) > MAX_LOOP_ITEMS:
            raise SandboxError(f"range() is limited to {MAX_LOOP_ITEMS} items")
        self._tick(len(r) // 10)
        return list(r)

    def _sum(self, v: Any, start: Any) -> Any:
        total = start
        for x in self._iter(v):
            if isinstance(x, bool) or not isinstance(x, (int, float)):
                raise SandboxError("sum() needs numbers")
            total = self._check(total + x)
        return total

    def _keyed(self, v: Any, key: Any) -> list[tuple[Any, Any]]:
        """key is a lambda, or a field name for a list of dicts: sorted(rows, key="amount")."""
        items = self._iter(v)
        if key is None:
            pairs = [(x, x) for x in items]
        elif isinstance(key, str):
            pairs = [(x[key], x) for x in items]
        else:
            pairs = [(key(x), x) for x in items]
        for k, _ in pairs:
            self._charge_compare(k)
        return pairs

    def _sorted(self, v: Any, key: Any = None, reverse: bool = False) -> list[Any]:
        pairs = self._keyed(v, key)
        self._tick(len(pairs))
        return [x for _, x in sorted(pairs, key=lambda p: p[0], reverse=bool(reverse))]

    def _pick(self, fn: Callable[..., Any], args: tuple[Any, ...], key: Any, default: Any) -> Any:
        pairs = self._keyed(args[0] if len(args) == 1 else list(args), key)
        return fn(pairs, key=lambda p: p[0])[1] if pairs else default

    def _min(self, *args: Any, key: Any = None, default: Any = None) -> Any:
        return self._pick(min, args, key, default)

    def _max(self, *args: Any, key: Any = None, default: Any = None) -> Any:
        return self._pick(max, args, key, default)

    def _print(self, *values: Any) -> None:
        for v in values:
            self._out_chars += self._weigh(v)
            if self._out_chars > self.max_output_chars:
                raise SandboxError("output is too large; print only the fields you need")
            self.output.append(_jsonable(v))

    # ------------------------------------------------------------------ statements
    def _block(self, body: list[ast.stmt]) -> None:
        for s in body:
            self._stmt(s)

    def _stmt(self, n: ast.stmt) -> None:
        self._tick()
        if isinstance(n, ast.Expr):
            self._eval(n.value)
        elif isinstance(n, ast.Assign):
            v = self._eval(n.value)
            for t in n.targets:
                self._assign(t, v)
        elif isinstance(n, ast.AugAssign):
            self._assign(n.target, self._binop(type(n.op), self._eval(_as_load(n.target)), self._eval(n.value)))
        elif isinstance(n, ast.If):
            self._block(n.body if self._eval(n.test) else n.orelse)
        elif isinstance(n, ast.For) and not n.orelse:
            for item in self._iter(self._eval(n.iter)):
                self._tick()
                self._assign(n.target, item)
                try:
                    self._block(n.body)
                except _Break:
                    break
                except _Continue:
                    continue
        elif isinstance(n, ast.While) and not n.orelse:
            while self._eval(n.test):
                self._tick()
                try:
                    self._block(n.body)
                except _Break:
                    break
                except _Continue:
                    continue
        elif isinstance(n, ast.Break):
            raise _Break
        elif isinstance(n, ast.Continue):
            raise _Continue
        elif not isinstance(n, ast.Pass):
            raise SandboxError(f"'{type(n).__name__}' is not supported in code")

    def _assign(self, t: ast.expr, v: Any) -> None:
        if isinstance(t, ast.Name):
            if t.id in self.functions or t.id in self._builtins:
                raise SandboxError(f"'{t.id}' is reserved")
            self.vars[t.id] = v
        elif isinstance(t, (ast.Tuple, ast.List)) and not any(isinstance(e, ast.Starred) for e in t.elts):
            items = self._iter(v)
            if len(items) != len(t.elts):
                raise SandboxError(f"expected {len(t.elts)} values to unpack, got {len(items)}")
            for e, x in zip(t.elts, items, strict=True):
                self._assign(e, x)
        elif isinstance(t, ast.Subscript) and not isinstance(t.slice, ast.Slice):
            box = self._eval(t.value)
            if not isinstance(box, (list, dict)):
                raise SandboxError("only lists and dicts can be changed")
            box[self._eval(t.slice)] = v
            self._check(box)
        else:
            raise SandboxError("this assignment is not supported")

    # ------------------------------------------------------------------ expressions
    def _eval(self, n: ast.expr) -> Any:
        self._tick()
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise SandboxError("code is nested too deeply")
        try:
            return self._check(self._expr(n))
        finally:
            self.depth -= 1

    def _expr(self, n: ast.expr) -> Any:  # noqa: PLR0911, PLR0912 - one branch per syntax node
        if isinstance(n, ast.Constant):
            if not isinstance(n.value, (str, int, float, bool, type(None))):
                raise SandboxError("this literal is not supported")
            return n.value
        if isinstance(n, ast.Name):
            if n.id in self.vars:
                return self.vars[n.id]
            raise SandboxError(f"'{n.id}' is not defined")
        if isinstance(n, ast.List):
            return [self._eval(e) for e in n.elts]
        if isinstance(n, ast.Tuple):
            return tuple(self._eval(e) for e in n.elts)
        if isinstance(n, ast.Set):
            return {self._eval(e) for e in n.elts}
        if isinstance(n, ast.Dict):
            out: dict[Any, Any] = {}
            for k, v in zip(n.keys, n.values, strict=True):
                if k is None:
                    more = self._eval(v)
                    if not isinstance(more, dict):
                        raise SandboxError("** needs a dict")
                    out.update(more)
                else:
                    out[self._eval(k)] = self._eval(v)
            return out
        if isinstance(n, ast.BinOp):
            return self._binop(type(n.op), self._eval(n.left), self._eval(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _UNARY:
            return _UNARY[type(n.op)](self._eval(n.operand))
        if isinstance(n, ast.BoolOp):
            stop_on = isinstance(n.op, ast.Or)
            v = None
            for e in n.values:
                v = self._eval(e)
                if bool(v) is stop_on:
                    return v
            return v
        if isinstance(n, ast.Compare):
            left = self._eval(n.left)
            for op, right_node in zip(n.ops, n.comparators, strict=True):
                right = self._eval(right_node)
                if isinstance(op, (ast.In, ast.NotIn)):
                    self._charge_compare(left, len(right) if isinstance(right, (list, tuple)) else 1)
                    self._tick(len(right) // 1000 if isinstance(right, (str, list, tuple)) else 0)
                elif not isinstance(op, (ast.Is, ast.IsNot)):
                    self._charge_compare(left)
                if not _CMP[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(n, ast.IfExp):
            return self._eval(n.body if self._eval(n.test) else n.orelse)
        if isinstance(n, ast.Subscript):
            return self._subscript(n)
        if isinstance(n, ast.JoinedStr):
            return self._fstring(n)
        if isinstance(n, (ast.ListComp, ast.GeneratorExp)):
            return list(self._comp(n.generators, lambda: self._eval(n.elt)))
        if isinstance(n, ast.SetComp):
            return set(self._comp(n.generators, lambda: self._eval(n.elt)))
        if isinstance(n, ast.DictComp):
            return dict(self._comp(n.generators, lambda: (self._eval(n.key), self._eval(n.value))))
        if isinstance(n, ast.Call):
            return self._call(n)
        if isinstance(n, ast.Attribute):
            raise SandboxError(f"'.{n.attr}' is not supported; read fields with [\"{n.attr}\"]")
        raise SandboxError(f"'{type(n).__name__}' is not supported in code")

    def _binop(self, op: type, a: Any, b: Any) -> Any:
        fn = _BIN.get(op)
        if fn is None:
            raise SandboxError(f"operator '{op.__name__}' is not supported")
        if op is ast.Mod and isinstance(a, str):
            raise SandboxError("use an f-string instead of % formatting")
        if op is ast.Mult:
            for seq, times in ((a, b), (b, a)):
                if isinstance(seq, (str, list, tuple)) and isinstance(times, int) and len(seq) * times > MAX_VALUE_SIZE:
                    raise SandboxError("value is too large")
        return self._new(fn(a, b))

    def _subscript(self, n: ast.Subscript) -> Any:
        box = self._eval(n.value)
        if not isinstance(box, (str, list, tuple, dict)):
            raise SandboxError(f"{type(box).__name__} has no items to read")
        if isinstance(n.slice, ast.Slice):
            lo, hi, step = (self._eval(x) if x is not None else None
                            for x in (n.slice.lower, n.slice.upper, n.slice.step))
            if isinstance(box, dict):
                raise SandboxError("a dict cannot be sliced")
            return self._new(box[lo:hi:step])
        key = self._eval(n.slice)
        if isinstance(box, dict) and key not in box:
            raise SandboxError(f"no field {key!r}; available: {', '.join(str(k)[:40] for k in list(box)[:15])}")
        return box[key]

    def _fstring(self, n: ast.JoinedStr) -> str:
        parts = []
        for p in n.values:
            if isinstance(p, ast.Constant):
                parts.append(str(p.value))
                continue
            if not isinstance(p, ast.FormattedValue) or p.conversion != -1:
                raise SandboxError("this f-string is not supported")
            v = self._eval(p.value)
            spec = self._fstring(p.format_spec) if isinstance(p.format_spec, ast.JoinedStr) else ""
            if spec and (not _FORMAT_SPEC.match(spec) or not isinstance(v, (str, int, float))):
                raise SandboxError(f"format '{spec[:20]}' is not supported")
            parts.append(format(v, spec) if spec else self._str(v))
        if sum(len(x) for x in parts) > MAX_VALUE_SIZE:
            raise SandboxError("value is too large")
        return str(self._new("".join(parts)))

    def _comp(self, gens: list[ast.comprehension], emit: Callable[[], Any]) -> Iterable[Any]:
        """Comprehension variables are restored afterwards, as in Python."""
        names = {x.id for g in gens for x in ast.walk(g.target) if isinstance(x, ast.Name)}
        saved = {k: self.vars[k] for k in names if k in self.vars}
        out: list[Any] = []

        def level(i: int) -> None:
            if i == len(gens):
                out.append(emit())
                if len(out) > MAX_VALUE_SIZE:
                    raise SandboxError("value is too large")
                return
            for item in self._iter(self._eval(gens[i].iter)):
                self._tick()
                self._assign(gens[i].target, item)
                if all(self._eval(c) for c in gens[i].ifs):
                    level(i + 1)

        try:
            level(0)
        finally:
            for k in names:
                self.vars.pop(k, None)
            self.vars.update(saved)
        return out

    def _lambda(self, n: ast.Lambda) -> Callable[[Any], Any]:
        """Only as key= of sorted/min/max, with one argument. It is never stored in a script variable."""
        a = n.args
        if len(a.args) != 1 or a.vararg or a.kwarg or a.kwonlyargs or a.posonlyargs or a.defaults:
            raise SandboxError("a key lambda takes exactly one argument")
        name = a.args[0].arg

        def key(x: Any) -> Any:
            had, old = name in self.vars, self.vars.get(name)
            self.vars[name] = x
            try:
                return self._eval(n.body)
            finally:
                if had:
                    self.vars[name] = old
                else:
                    self.vars.pop(name, None)

        return key

    def _call(self, n: ast.Call) -> Any:
        if any(isinstance(a, ast.Starred) for a in n.args) or any(k.arg is None for k in n.keywords):
            raise SandboxError("* and ** are not supported in calls")
        if isinstance(n.func, ast.Attribute):
            obj = self._eval(n.func.value)
            if n.func.attr not in _METHODS.get(type(obj), ()):
                raise SandboxError(f"method .{n.func.attr}() is not supported on {type(obj).__name__}")
            if n.keywords:
                raise SandboxError("methods take positional arguments only")
            return self._method(obj, n.func.attr, [self._eval(a) for a in n.args])
        if not isinstance(n.func, ast.Name):
            raise SandboxError("this call is not supported")
        name = n.func.id
        fn = self.functions.get(name) or self._builtins.get(name)
        if fn is None:
            known = ", ".join(sorted([*self.functions, *self._builtins]))
            raise SandboxError(f"function '{name}' is not available. Available: {known}")
        args = [self._eval(a) for a in n.args]
        kwargs = {}
        for k in n.keywords:
            takes_lambda = k.arg == "key" and name in ("sorted", "min", "max") and isinstance(k.value, ast.Lambda)
            kwargs[str(k.arg)] = self._lambda(k.value) if takes_lambda else self._eval(k.value)  # type: ignore[arg-type]
        return fn(*args, **kwargs)

    def _method(self, obj: Any, name: str, args: list[Any]) -> Any:
        if isinstance(obj, str):
            self._tick(len(obj) // 100)
            if name == "join":
                parts = self._iter(args[0]) if len(args) == 1 else []
                if sum(len(p) for p in parts if isinstance(p, str)) + len(obj) * len(parts) > MAX_VALUE_SIZE:
                    raise SandboxError("value is too large")
                return self._new(obj.join(parts))
            if name == "replace" and len(args) >= 2 and isinstance(args[0], str) and isinstance(args[1], str):
                hits = obj.count(args[0])
                if len(obj) + hits * len(args[1]) > MAX_VALUE_SIZE:
                    raise SandboxError("value is too large")
        elif args and name in ("extend", "update"):
            if len(self._iter(args[0])) + len(obj) > MAX_VALUE_SIZE:
                raise SandboxError("value is too large")
        elif args and name in ("index", "count"):
            self._charge_compare(args[0], len(obj))
        elif name in ("insert", "pop", "reverse"):
            self._tick(len(obj) // 1000)
        res = getattr(obj, name)(*args)
        self._check(obj)
        if isinstance(obj, dict) and name in ("keys", "values", "items"):
            return self._new(list(res))
        return self._new(res) if isinstance(res, (list, dict, set)) and res is not obj else res


def _as_load(t: ast.expr) -> ast.expr:
    if isinstance(t, (ast.Name, ast.Subscript)):
        return t  # _expr reads the node regardless of its Store context
    raise SandboxError("this assignment is not supported")


def _jsonable(v: Any, depth: int = 0) -> Any:
    if depth > MAX_DEPTH:
        raise SandboxError("output is nested too deeply")
    if isinstance(v, dict):
        return {str(k): _jsonable(x, depth + 1) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x, depth + 1) for x in v]
    if isinstance(v, set):
        return [_jsonable(x, depth + 1) for x in sorted(v, key=str)]
    if isinstance(v, float) and not math.isfinite(v):
        return str(v)  # NaN and Infinity are not valid JSON
    return v
