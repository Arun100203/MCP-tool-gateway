# MCP Gateway — Features, Functionality and Limitations

> What the system does today, how to use each capability, what was measured, and where its limits are.
> See also: [Architecture](01-architecture-and-decisions.md) · [Deployment](02-deployment-guide.md) · [Benefits](04-benefits.md)

## 1. Feature overview

| Area | Feature | Where |
|---|---|---|
| Token reduction | One MCP tool (`tool_gateway`, ≈ 568 tokens) replaces every upstream tool definition | `server.py` |
| | Compact search cards (tool id, one-line description, flags) instead of full schemas | `models.ToolRecord.card` |
| | On-demand compact schemas (`describe`, or `include_schema` on search) | `registry/compact.py` |
| | Results normalized and trimmed to a token budget (default 2,000; JSON-aware: keeps structure, cuts long lists/strings, says how much was cut) | `execution/normalizer.py` |
| | `action=code`: a sandboxed script calls read-only tools and only what it prints reaches the model | `execution/code.py`, `execution/sandbox.py` |
| | Permission-aware visibility: callers only ever see tools they may run | `auth.Policy` |
| Multi-server | Upstreams over Streamable HTTP, SSE, stdio (local only) and in-process | `upstream/manager.py` |
| | Secrets in upstream headers/env from SSM or environment (`ssm:/…`, `env:…`) | `secrets.py` |
| | Per-server circuit breaker (5 failures → 30 s open), retries only for read-only/idempotent tools | `upstream/manager.py` |
| | Failing upstream at sync keeps its last known tools | `registry/sync.py` |
| Registry | Central registry in DynamoDB; scheduled + on-demand sync; incremental re-embedding (only changed tools) | `registry/sync.py`, `search/index.py` |
| | Per-tool overrides: expected duration, max runtime, idempotent, disabled, tags, search hints | `config.ToolOverride` |
| | Annotations honored: read-only, destructive, idempotent | `registry/sync.to_record` |
| Search | Hybrid ranking: exact vector cosine + BM25 + name match + action intent, fused with RRF | `search/index.py`, `intent.py` |
| | Bedrock Titan v2 embeddings (256/512/1024 dims) with query-embedding cache; offline hashing embedder | `search/embeddings.py` |
| | Optional Qdrant mirror (self-hosted or Qdrant Cloud free tier) with automatic fallback | `search/retriever.py` |
| | `search_hints` per tool (everyday words, indexed only, never shown to the agent) and abbreviation expansion (PR, repo) | `config.ToolOverride`, `search/embeddings.py` |
| | Multi-intent queries split and interleaved | `orchestration/planner.py` |
| | Search/describe result caching (5 min / until schema changes) | `gateway.py` |
| Execution | JSON Schema validation (Draft 2020-12) before calling upstreams, with fix hints | `execution/validator.py` |
| | One response shape for every server: text, JSON (auto-parsed), images, audio, resource links, embedded resources, structured content, errors | `execution/normalizer.py` |
| | Automatic sync/async routing from configured or learned durations; learning from timeouts | `gateway.execute`, `jobs.service.expected_duration` |
| Long jobs | SQS-backed jobs; Lambda for ≤ 10 min, Fargate for anything longer (up to a 4 h hard cap) | `jobs/` |
| | Idempotency keys, cancel, max runtime, heartbeats, progress, ETA-based polling hints | `jobs/service.py` |
| | Sweeper for stale/over-time/undispatched jobs; SIGTERM handling in Fargate | `jobs/service.sweep`, `entrypoints/fargate_job.py` |
| | Signed webhooks (HMAC-SHA256, timestamped), per-tenant secrets, domain allowlist, SSRF checks | `jobs/webhook.py` |
| | Results in S3 for 7 days, fetched trimmed via `job op=result` or a presigned URL | `jobs/service.result` |
| Security | API keys (peppered hashes, expiry, revocation) and Cognito sign-in for people | `auth/`, `login.tf` |
| | Personal connections: each person uses their own account, by pasted token or OAuth sign-in on `/connect`; encrypted, no shared fallback, private jobs | `auth/connections.py`, `connect_page.py` |
| | Roles and tenants with allow/deny globs; admin role; destructive-tool permission | `config.RolePolicy`, `auth.Policy` |
| | Explicit `confirm=true` for destructive tools | `gateway.execute` |
| | Tool-poisoning defenses: sanitization, quarantine, schema-hash pinning, approval | `registry/sanitize.py`, `sync.py` |
| | Fixed-window rate limits per tenant/key; API Gateway throttling | `auth.RateLimiter`, Terraform |
| | Data-leak scanning: credentials, payment cards and US SSNs are masked in results and refused in arguments | `execution/dlp.py` |
| | AWS-hosted MCP servers: signed requests as a role that can only list and describe, one session per caller | `upstream/aws_auth.py`, `aws_read.tf` |
| | Audit log (action, principal, outcome, argument **keys** only); secret redaction in all logs | `logging.py` |
| Measurement | Per-call token and USD savings vs direct exposure (also vs prompt-cached direct) | `metrics/savings.py` |
| | Online selection accuracy: hit@1/3/5, MRR from search → execute pairs | `gateway._record_selection` |
| | Offline retrieval evaluation with CI gate | `eval/retrieval_eval.py` |
| | Direct vs dynamic benchmark: free simulation and real Claude runs (direct, direct + caching, dynamic) | `eval/benchmark.py` |
| Operations | `/health`, `/v1/savings`, `/v1/admin/sync`, `/v1/jobs/{id}` | `server.py` |
| | CLI: serve, sync, keys, tools (list/approve), search, jobs, savings, eval, bench | `cli.py` |
| | $5 budget alerts, 5 CloudWatch alarms, kill switch, EMF metrics | Terraform `monitoring.tf` |
| | Terraform (bootstrap/module/envs), GitHub Actions with OIDC, one arm64 image | `infra/`, `.github/` |

## 2. Functionality reference

### 2.1 Agent-facing tool (`tool_gateway`)

| Call | Behavior |
|---|---|
| `{"action":"search","query":"…"}` | Up to `top_k` (5, max 10) cards ranked by relevance; `score` in 0..1. Empty results include a hint. |
| `+ "include_schema": true` | Adds `top_schema` for the best match (saves a describe call). |
| `{"action":"describe","tools":["a.b"]}` | Up to 3 compact schemas with hints (`read_only`, `destructive`, `requires_confirm`, `expected_duration_s`). |
| `{"action":"execute","tool":"a.b","arguments":{…}}` | Validated call; result trimmed to `max_tokens` (default 2,000). |
| `+ "mode":"async"` / `"sync"` | Force a job / force a direct call (25 s limit). |
| `+ "confirm": true` | Required for destructive tools, after the user agreed. |
| `+ "idempotency_key":"…"` | Same key within 24 h returns the existing job instead of starting another. |
| `+ "callback_url":"https://…"` | Forces a job and sends a signed webhook when it finishes. |
| `{"action":"code","code":"…"}` | Runs a short script; returns what it prints, trimmed to `max_tokens`. See 2.1.1. |
| `{"action":"job","job_id":"…"}` | Status, progress, message, ETA, `poll_after_s`. |
| `+ "op":"result"` / `"cancel"` | Stored result (trimmed) / cancel a queued or running job. |

#### 2.1.1 `action=code`

```python
rows = call('github.list_commits', {'owner': 'me', 'repo': 'app', 'perPage': 5})
details = call_many([['github.get_commit', {'owner': 'me', 'repo': 'app', 'sha': r['sha']}] for r in rows])
print([{'sha': d['sha'][:7], 'files': len(d['files'])} for d in details])
```

`call(tool, args)` returns one tool's data; `call_many([[tool, args], …])` runs up to 5 at a time and keeps the order.
The language is a small Python subset: variables, `if`/`for`/`while`, comprehensions, f-strings, common string, list
and dict methods, and `len sum min max sorted range enumerate zip print …`. There is no `import`, `def`, `try`,
attribute access, file or network access.

Every inner call passes the same role, quarantine, schema and rate-limit checks as `execute` and must be
**read-only**. Limits: 20 s, 20 calls, 200,000 steps, 8,000 characters (`MGW_CODE_*`; `MGW_CODE_ENABLED=false`
turns it off).

Measured on the real GitHub server (estimated tokens):

| Script | Data read by the script | Returned to the model |
|---|---|---|
| Date and message of the last 5 commits | 1,318 | 120 |
| Files changed in each of the last 5 commits (6 calls) | 3,770 | 109 |

### 2.2 HTTP endpoints

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /.well-known/oauth-protected-resource[/mcp]` | public | Tells MCP clients where to sign in (RFC 9728). |
| `POST /mcp` | key/JWT | MCP Streamable HTTP (stateless, JSON responses). |
| `GET /health` | none | Liveness and version. |
| `GET /v1/savings?days=7[&tenant=…\|*]` | key/JWT (admin for other tenants) | Token/cost savings, selection accuracy, catalog size vs gateway size, daily rows. |
| `POST /v1/admin/sync` | admin | Re-discover upstream tools and republish the index. |
| `GET /v1/jobs/{id}` | key/JWT (same tenant) | Job status for non-MCP callers (dashboards, orchestrators). |

Personal connections (all with the person's own gateway key or login):

| Endpoint | Purpose |
|---|---|
| `GET /connect`, `GET /oauth/callback` | Public static pages; they hold no data |
| `GET /v1/connections` | The caller's own connections (never the tokens) |
| `POST /v1/connections/{server}/token` | Check and save a pasted token |
| `POST /v1/connections/{server}/start`, `/finish` | OAuth sign-in with PKCE; both must come from the same person |
| `DELETE /v1/connections/{server}` | Disconnect |

### 2.3 CLI

`mcp-gateway serve | sync | keys create/list/revoke | tools list/approve | search | jobs list/show/sweep | savings | eval | bench`.
It works against the local backend or, with the `cli_env` exported, against an AWS environment.

## 3. Measured results (sample catalog: 3 servers, 47 tools)

### 3.1 Retrieval accuracy (`mcp-gateway eval`, 50 labelled queries, hashing embedder)

| Metric | Value |
|---|---|
| Top-1 accuracy | 0.78 |
| Recall@3 | 0.94 |
| Recall@5 | 0.98 |
| MRR | 0.869 |
| nDCG@5 | 0.897 |
| Search latency (in-memory index) | p50 ≈ 0.3–0.4 ms, p95 ≈ 0.4–0.5 ms |

The CI gate fails the build below recall@3 = 0.90. These numbers use the **offline, lexical** hashing embedder and
a query set that was also used while tuning the ranker (see limitation L17); Bedrock Titan embeddings are
measured below on the GitHub tools.

**GitHub tools with Bedrock Titan** (the deployed configuration: 51 tools, 44 questions per set). The held-out set was
written before any change and was not used for tuning, so it is the fairer number:

| Set | Top-1 before → after | Recall@3 before → after | Recall@5 before → after |
|---|---|---|---|
| Held-out (`github_holdout.jsonl`) | 0.659 → **0.705** | 0.932 → **0.977** | 0.977 → 0.977 |
| Tuning (`github.jsonl`) | 0.545 → 0.750 | 0.886 → 0.932 | 0.955 → 0.977 |

These sets need the GitHub upstream, so they are not part of the CI gate.

### 3.2 Direct exposure vs dynamic discovery (`mcp-gateway bench`, 8 multi-step tasks, Opus 5.5 prices)

| Strategy | Input tokens | Output tokens | Tool calls | Cost | vs direct |
|---|---|---|---|---|---|
| Direct (all 47 tools in context) | 159,935 | 1,876 | 15 | $0.677 | — |
| Direct + prompt caching | 159,935 | 1,876 | 15 | $0.363 | −46% |
| **Dynamic (gateway)** | **68,677** | 2,852 | 31 | **$0.332** | **−51%** |
| **Dynamic + prompt caching** | 68,677 | 2,852 | 31 | **$0.163** | **−76%** |

All 8 tasks found their tools through search (100% selection). The gateway uses about twice as many tool calls
(search + execute per step) and ~50% more output tokens, and still wins on cost because each turn carries a ~568
token definition instead of ~6,300, and large results are trimmed.

Definition overhead per request as the catalog grows (average 133 tokens per tool in the sample):

| Tools | Direct definitions | Gateway definition | Saved per request | Saved per 1,000 requests (Opus 5.5 input) |
|---|---|---|---|---|
| 10 | 1,335 | 568 | 767 | $3.07 |
| 50 | 6,677 | 568 | 6,109 | $24.44 |
| 100 | 13,355 | 568 | 12,787 | $51.15 |
| 250 | 33,388 | 568 | 32,820 | $131.28 |
| 500 | 66,776 | 568 | 66,208 | $264.83 |
| 1,000 | 133,553 | 568 | 132,985 | $531.94 |

These are simulation results: real upstream calls and real trimming, but token counts from the heuristic
estimator and a modelled agent loop. Run `mcp-gateway bench --mode llm` (or the `llm-benchmark` workflow) to
measure billed usage and task success with real Claude runs before quoting numbers externally.

## 4. Limitations

### Protocol and runtime

| # | Limitation | Impact | Mitigation / path forward |
|---|---|---|---|
| L1 | **Synchronous calls are limited to ~25 s** (API Gateway HTTP API max 30 s). | Slow tools must run as jobs. | Automatic routing; configure `expected_duration_s`; learned durations. |
| L2 | **The first timeout of an unknown, non-idempotent tool returns `timeout_retry_async`** instead of re-running it. | The agent must retry with `mode:"async"`; the upstream may have already acted. | Declare durations/idempotency in config for slow tools. |
| L3 | **Stateless MCP**: no server→client notifications on the gateway connection (no streamed progress, sampling or elicitation relayed to the agent). | Progress is visible only by polling `job` or through webhooks. | Jobs + webhooks; a stateful deployment (container) could add streaming later. |
| L4 | **Tools only**: upstream MCP *resources* and *prompts* are not proxied. | Agents needing resources must connect to that server directly. | Could be added as additional actions. |
| L5 | **A new upstream connection per call** (no pooling across Lambda invocations). | +50–300 ms per execute depending on the upstream. | Fine for agent workloads; a container deployment could pool. |
| L6 | **stdio upstreams cannot run in Lambda.** | Local-only servers need wrapping. | Run them as small HTTP services (`transport: http`). |
| L7 | **Lambda cold starts** (~1–3 s for the image on a fresh container). | First request after idle is slower. | Provisioned concurrency (costs money) if latency matters. |
| L8 | **Fargate start-up adds 30–60 s** and jobs have a **4 h hard cap** (default 1 h). | Very short "long" jobs pay the start-up; multi-day work is out of scope. | Lambda handles known ≤ 10 min jobs; raise caps deliberately. |
| L9 | The MCP **Tasks** extension for upstream-native async calls is not used; jobs hold the upstream call open in the worker. | An upstream that drops long connections fails the job. | Use upstreams that support long calls, or add Tasks support. |

### Search and accuracy

| # | Limitation | Impact | Mitigation |
|---|---|---|---|
| L10 | The **hashing embedder is lexical**; it does not understand paraphrases. | Lower recall on unusual wording in dev/CI. | Use Bedrock Titan in AWS (default) or fastembed locally. |
| L11 | The **action-intent rules and multi-intent splitter are English-centric** regular expressions. | Other languages fall back to vector + BM25 only. | Multilingual embeddings (Titan v2 is multilingual) still apply. |
| L12 | **Index held in Lambda memory**; practical up to roughly 50k tools. | Larger catalogs need more memory per container. | Enable the Qdrant mirror. |
| L13 | **Selection accuracy is inferred** from search→execute pairs, not from ground truth. | An agent that executes a wrong tool counts as a "hit" if search offered it. | Use the offline eval and LLM benchmark for ground truth. |

### Measurement

| # | Limitation | Impact | Mitigation |
|---|---|---|---|
| L14 | **Per-call savings use a heuristic token estimate** (≈ ±15%) unless `MGW_TOKEN_COUNTER=anthropic`. | Reported savings are estimates. | Enable `count_tokens` at sync; run the LLM benchmark for billed numbers. |
| L15 | The savings baseline assumes a direct connection would load **all tools visible to the caller** on every model request. | Clients that already filter tools save less than reported. | Compare against your actual baseline with the benchmark. |
| L16 | Model-side costs only: savings ignore the gateway's own AWS cost (≈ $0.000006 per call). | Negligible at these prices, but not netted out. | — |
| L17 | The 50-query eval set was **also used while tuning** the ranker. | Retrieval numbers are optimistic for unseen catalogs. | Add a held-out query set from real traffic. |

### Security and operations

| # | Limitation | Impact | Mitigation |
|---|---|---|---|
| L18 | **Revoked keys work for up to ~6 minutes** (5 min API Gateway authorizer cache + 60 s app cache). | Delayed revocation. | Lower `authorizer_result_ttl_in_seconds` (more authorizer invocations). |
| L19 | In AWS, keys must be sent as `Authorization: Bearer …` (the authorizer's identity source); `x-api-key` works only locally. | Client configuration detail. | — |
| L20 | **Webhook delivery**: 2 Lambda async retries (~3 min), then a DLQ; at-least-once delivery. | A receiver down for longer misses the push (the result is still pollable). | Alarm on the webhook DLQ; receivers de-duplicate on the `X-MGW-Delivery-Id` header (`<job_id>:<event>`, the same on every retry). |
| L21 | ~~Webhook DNS check is time-of-check~~ **Fixed**: delivery repeats every check (https, allowlist, public IPs) at send time and connects to the exact IP it checked, with TLS verified against the real hostname (SNI). | No DNS-rebinding window remains. | — |
| L22 | **Rate limiting is fixed-window per minute** (bursts at window edges). | Approximate fairness. | API Gateway throttling also applies. |
| L23 | **Budgets alert, they do not stop spending**; AWS billing data lags 8–24 h. | Overspend is possible before an alert. | Invocation alarm (near real time) + reserved-concurrency kill switch. |
| L24 | **Generated secrets are in Terraform state.** | State bucket access = secret access. | Private, encrypted, versioned state bucket; rotate in SSM after creation if required. |
| L25 | **Deploy role uses `PowerUserAccess`** plus project-scoped IAM. It cannot change itself, but it can still create a powerful role with a project name. | Whoever can push to the main branch can reach the whole account. | Protect the branch; add a permissions boundary for production accounts. |
| L26 | **Fargate tasks run in public subnets** (outbound only, no inbound rules). | Some policies forbid public IPs. | Private subnets + NAT gateway (≈ $32/month more). |
| L27 | **No WAF**, single region, no multi-region failover. | Basic edge protection only. | Add AWS WAF (≈ $5+/month) and a second region if needed. |
| L28 | **Upstream config is baked into the image**: changing upstreams needs a deploy. | Minutes, not seconds. | CI deploys on merge; config could move to S3/SSM later. |
| L29 | DynamoDB items are limited to 400 KB: very large tool schemas or job arguments do not fit. | Rare; arguments are capped at 256 KB. | Keep large inputs in S3 and pass references. |
| L30 | Quarantined tools stay unavailable until an admin approves them. | Legitimate upstream changes need a human step. | `mcp-gateway tools list --quarantined` / `tools approve`; set `pin_schemas: false` to relax. |
| L31 | Gateway-side tenant isolation is logical (tenant field + policy), in one table and bucket. | Not a hard multi-tenant boundary. | Separate stacks/accounts for strict isolation. |
| L32 | `security.allow_http_webhooks: true` (set in the **local** `config/gateway.yaml` so webhooks can reach `http://localhost`) disables the https, allowlist and public-IP checks entirely. | Unsafe if copied to a deployed config. | `config/gateway.aws.yaml` sets it to `false`, and the gateway refuses to start with `backend=aws` if it is `true`. |
| L33 | **The code sandbox is an interpreter, not a separate VM.** Scripts are never compiled or passed to `exec`; only listed syntax and methods run. But it shares the API Lambda's process. | A bug in the interpreter would be a bug inside the gateway. | Read-only tools only, hard limits, attack and fuzz tests; `MGW_CODE_ENABLED=false` turns it off. |
| L34 | `action=code` cannot call write tools, start jobs or run longer than 20 s. | Those need `execute`. | By design: a script cannot ask the user to confirm. |
| L35 | Servers **without** `user_auth` (none in the AWS config today) use one shared token: every caller acts as that account. | The vendor's permissions and logs do not see the real person. | Add `user_auth` to the server, or use a least-privilege service account. |
| L36 | **A person is identified by tenant + subject.** Two people whose gateway keys have the same subject share one connection. | One could use the other's account. | Give each person their own key with their own subject. |
| L37 | The gateway holds people's tokens. They are encrypted, but whoever administers the AWS account can read the key and decrypt them. | Administrators must be trusted. | Use a company account with few administrators, and limited tokens. |
| L38 | OAuth needs a client you registered with the provider; automatic client registration is not supported. Each Google app is a separate sign-in. **Sign-in was tested with a fake provider, not with Google.** | Setup work; up to six sign-ins for Google. | — |
| L39 | Disconnecting deletes the stored token but does not revoke it at the provider. | It stays valid there until it expires. | Remove it in the provider's account settings too. |
| L40 | A login is valid for 60 minutes and the authorizer caches it for 5. | Someone disabled in Cognito can keep working for up to 65 minutes. | Lower `access_token_validity`. |
| L41 | A person's gateway key and their Cognito login are two identities. | Accounts connected with one are not visible with the other. | Use the login for people and keys only for scripts. |
| L42 | Real Cognito sign-in with Claude Code works; renewal after 60 minutes was not observed yet. | A person might have to sign in again. | — |
| L43 | "Read-only" is what each vendor says about its own tools. New or suddenly safer tools are held for approval, but the first list is trusted. | A mislabelled tool could write. | Give every token read-only permissions, so the vendor refuses writes. |
| L44 | Python dependencies are not locked by hash. | A hijacked package release could enter the next image. | Build from a hash-locked requirements file. |
| L45 | Data-leak scanning matches known patterns. | Encoded or split values, numbers stored as JSON numbers, names and addresses are not found; a test card number is masked too. | It is a safety net: still give every token the least access. |
| L46 | Everyone with access to the `aws` server shares one read-only role, for the AWS account the gateway runs in. Lists can include Lambda environment variables. | A person sees all resource names in that account, whatever their own AWS permissions are. | Keep secrets in SSM, not in environment variables; remove `aws.*` from a role that should not have it. CloudTrail shows each caller's session name. |

## 5. Verification status

| Check | Status |
|---|---|
| Unit, integration (moto), over-the-wire MCP and Lambda handler tests | 300 tests passing; end-to-end run against the live local server (search, describe, execute, trimming, long job, signed webhook, savings, 401 without key) (`make test`) |
| Lint (`ruff`) | clean |
| Retrieval gate | passing (recall@3 0.94 ≥ 0.90) |
| Container image | builds; Lambda handler answers `/health`, `tools/list` and `tools/call` under the Lambda runtime emulator; Fargate entry point imports |
| Terraform | written for AWS provider 6.x; `fmt`/`validate` run in CI (`ci.yml`). Not yet applied to a real account. |
| Real Claude benchmark (`--mode llm`) | loop verified with a scripted client; not run against the API (it costs money; run it manually) |
