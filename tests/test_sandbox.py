"""The code sandbox: useful scripts work, and hostile ones fail quickly with a clear error."""

from __future__ import annotations

import time

import pytest

from mcp_gateway.execution.sandbox import Sandbox, SandboxError

ROWS = [{"id": i, "team": "a" if i % 3 else "b", "amount": i * 10, "tags": ["x"]} for i in range(200)]


def run(code: str, **kw):
    return Sandbox({"call": lambda tool, args=None: ROWS}, **kw).run(code)


@pytest.mark.parametrize(("code", "expected"), [
    ("1 + 2", 3),
    ("rows = call('t')\nprint(len(rows))", 200),
    ("[r['id'] for r in call('t') if r['amount'] > 1970]", [198, 199]),
    ("t = {}\nfor r in call('t'):\n    t[r['team']] = t.get(r['team'], 0) + r['amount']\nt", {"b": 66330, "a": 132670}),
    ("sorted(call('t'), key=lambda r: -r['amount'])[0]['id']", 199),
    ("max(call('t'), key='amount')['id']", 199),
    ("f\"{sum(r['amount'] for r in call('t')) / 3:,.2f}\"", "66,333.33"),
    ("x = 0\nwhile True:\n    x += 1\n    if x > 5:\n        break\nx", 6),
    ("a, b = 1, 2\nprint(a)\nprint(b)", [1, 2]),
    ("'b,a'.split(',')[1].upper()", "A"),
    ("{k: v for k, v in {'a': 1, 'b': 2}.items() if v > 1}", {"b": 2}),
    ("i = 7\n_ = [i for i in range(3)]\ni", 7),
    ("float('nan')", "nan"),
])
def test_useful_scripts(code, expected):
    assert run(code) == expected


@pytest.mark.parametrize("code", [
    "import os", "from os import path", "open('/etc/passwd')", "eval('1')", "exec('1')", "__import__('os')",
    "().__class__", "''.__class__.__mro__", "call.__globals__", "len.__self__",
    "[].__class__.__base__.__subclasses__()",
    "'{0.__class__}'.format(1)", "'x'.format_map({})", "f'{call!r}'", "getattr(1, 'real')", "globals()", "vars()",
    "def f():\n    pass", "class A:\n    pass", "lambda: 1", "x = lambda r: r", "f = len\nf([1])", "print(len)",
    "try:\n    1\nexcept Exception:\n    pass", "with x:\n    pass", "async def f():\n    pass", "global x", "del x",
    "assert 1", "raise 1", "x: int = 1", "(y := 1)", "len = 5", "call = 5", "for call in [1]:\n    pass", "b'x'",
    "1j", "...", "2 ** 9999", "1 << 9999", "a @ b", "call(*[1])", "call(**{})", "'%s' % 1", "break", "yield 1",
    "{}['missing']", "[1][5]", "1 / 0", "undefined", "'a' + 1", "x = (", "max([1], key=lambda a, b: a)",
    "'x'.encode()", "[].sort()", "{'a': 1}.fromkeys([1])", "f'{1:>9999}'", "f'{1:{99999}}'", "int('9' * 5000)",
])
def test_blocked(code):
    with pytest.raises(SandboxError):
        run(code)


@pytest.mark.parametrize("code", [
    "while True:\n    pass",
    "x = 'a' * 10**9",
    "x = 'a'\nwhile True:\n    x = x + x",
    "x = [0]\nwhile True:\n    x.extend(x)",
    "x = 9\nwhile True:\n    x = x * x",
    "keep = []\nwhile True:\n    keep.append('ab' * 200000)",
    "keep = []\nwhile True:\n    keep.append(range(100000))",
    "keep = []\nx = [0] * 400000\nwhile True:\n    keep.append(x[:])",
    "keep = []\nx = [0] * 400000\nwhile True:\n    keep.append(x.copy())",
    "[a for a in range(99999) for b in range(99999)]",
    # shared nesting: tiny in memory, exponential to compare, hash or print
    "a = [1]\nb = [1]\nfor i in range(50):\n    a = [a, a]\n    b = [b, b]\na == b",
    "a = [1]\nb = [1]\nfor i in range(50):\n    a = [a, a]\n    b = [b, b]\na in [b]",
    "a = [1]\nb = [1]\nfor i in range(50):\n    a = [a, a]\n    b = [b, b]\n[b].index(a)",
    "a = [1]\nb = [1]\nfor i in range(50):\n    a = [a, a]\n    b = [b, b]\nsorted([a, b])",
    "a = (1,)\nfor i in range(50):\n    a = (a, a)\n{a: 1}",
    "x = [(1,)]\nfor i in range(50):\n    x.append(zip(x[-1:], x[-1:])[0])\nset(x)",
    "a = [1]\nfor i in range(50):\n    a = [a, a]\nprint(a)",
    "a = [1]\nfor i in range(50):\n    a = [a, a]\nstr(a)",
    "a = []\na.append(a)\nprint(a)",
    "s = 'a' * 400000\nt = 'a' * 399999 + 'a'\nx = [t] * 400000\ns in x",
    "('a' * 1000).join('b' * 100000)",
    "('a' * 400000).replace('', 'bbbb')",
    "-" * 7999 + "1",
    "(" * 3999 + ")" * 3999,
    "[" * 90 + "]" * 90,
    "x = 1\n" * 2000,
])
def test_resource_attacks_stop_quickly(code):
    import resource

    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    t = time.monotonic()
    with pytest.raises(SandboxError):
        run(code, deadline=time.monotonic() + 3)
    assert time.monotonic() - t < 4
    assert resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before < 300_000  # KB


def test_output_limit_and_helpful_errors():
    with pytest.raises(SandboxError, match="output is too large"):
        run("for i in range(100):\n    print('a' * 10000)", max_output_chars=50_000)
    with pytest.raises(SandboxError, match="line 2: no field 'nope'; available: id, team, amount"):
        run("r = call('t')[0]\nr['nope']")
    with pytest.raises(SandboxError, match=r"read fields with \[\"id\"\]"):
        run("call('t')[0].id")
