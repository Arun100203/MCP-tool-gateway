# MCP Gateway — Features, Functionality and Limitations

> What the system does today, how to use each capability, what was measured, and where its limits are.
> See also: [Architecture](01-architecture-and-decisions.md) · [Deployment](02-deployment-guide.md) · [Benefits](04-benefits.md)

## 1. Feature overview

| Area | Feature | Where |
|---|---|---|
| Token reduction | One MCP tool (`tool_gateway`, ≈ 465 tokens) replaces every upstream tool definition | `server.py` |
| | Compact search cards (tool id, one-line description, flags) instead of full schemas | `models.ToolRecord.card` |
| | On-demand compact schemas (`describe`, or `include_schema` on search) | `registry/compact.py` |
| | Results normalized and trimmed to a token budget (default 2,000; JSON-aware: keeps structure, cuts long lists/strings, says how much was cut) | `execution/normalizer.py` |
| | Permission-aware visibility: callers only ever see tools they may run | `auth.Policy` |
| Multi-server | Upstreams over Streamable HTTP, SSE, stdio (local only) and in-process | `upstream/manager.py` |
| | Secrets in upstream headers/env from SSM or environment (`ssm:/…`, `env:…`) | `secrets.py` |
| | Per-server circuit breaker (5 failures → 30 s open), retries only for read-only/idempotent tools | `upstream/manager.py` |
| | Failing upstream at sync keeps its last known tools | `registry/sync.py` |
| Registry | Central registry in DynamoDB; scheduled + on-demand sync; incremental re-embedding (only changed tools) | `registry/sync.py`, `search/index.py` |
| | Per-tool overrides: expected duration, max runtime, idempotent, disabled, tags | `config.ToolOverride` |
| | Annotations honored: read-only, destructive, idempotent | `registry/sync.to_record` |
| Search | Hybrid ranking: exact vector cosine + BM25 + name match + action intent, fused with RRF | `search/index.py`, `intent.py` |
| | Bedrock Titan v2 embeddings (256/512/1024 dims) with query-embedding cache; offline hashing embedder | `search/embeddings.py` |
| | Optional Qdrant mirror (self-hosted or Qdrant Cloud free tier) with automatic fallback | `search/retriever.py` |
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
| Security | API keys (peppered hashes, expiry, revocation), optional JWT/OIDC | `auth/` |
| | Roles and tenants with allow/deny globs; admin role; destructive-tool permission | `config.RolePolicy`, `auth.Policy` |
| | Explicit `confirm=true` for destructive tools | `gateway.execute` |
| | Tool-poisoning defenses: sanitization, quarantine, schema-hash pinning, approval | `registry/sanitize.py`, `sync.py` |
| | Fixed-window rate limits per tenant/key; API Gateway throttling | `auth.RateLimiter`, Terraform |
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
| `{"action":"job","job_id":"…"}` | Status, progress, message, ETA, `poll_after_s`. |
| `+ "op":"result"` / `"cancel"` | Stored result (trimmed) / cancel a queued or running job. |

### 2.2 HTTP endpoints

| Endpoint | Auth | Purpose |
|---|---|---|
| `POST /mcp` | key/JWT | MCP Streamable HTTP (stateless, JSON responses). |
| `GET /health` | none | Liveness and version. |
| `GET /v1/savings?days=7[&tenant=…\|*]` | key/JWT (admin for other tenants) | Token/cost savings, selection accuracy, catalog size vs gateway size, daily rows. |
| `POST /v1/admin/sync` | admin | Re-discover upstream tools and republish the index. |
| `GET /v1/jobs/{id}` | key/JWT (same tenant) | Job status for non-MCP callers (dashboards, orchestrators). |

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
expected to do better on paraphrases, but that has not been measured here.

### 3.2 Direct exposure vs dynamic discovery (`mcp-gateway bench`, 8 multi-step tasks, Opus 5.5 prices)

| Strategy | Input tokens | Output tokens | Tool calls | Cost | vs direct |
|---|---|---|---|---|---|
| Direct (all 47 tools in context) | 159,935 | 1,876 | 15 | $0.677 | — |
| Direct + prompt caching | 159,935 | 1,876 | 15 | $0.363 | −46% |
| **Dynamic (gateway)** | **64,660** | 2,852 | 31 | **$0.316** | **−53%** |
| **Dynamic + prompt caching** | 64,660 | 2,852 | 31 | **$0.157** | **−77%** |

All 8 tasks found their tools through search (100% selection). The gateway uses about twice as many tool calls
(search + execute per step) and ~50% more output tokens, and still wins on cost because each turn carries a ~465
token definition instead of ~6,300, and large results are trimmed.

Definition overhead per request as the catalog grows (average 133 tokens per tool in the sample):

| Tools | Direct definitions | Gateway definition | Saved per request | Saved per 1,000 requests (Opus 5.5 input) |
|---|---|---|---|---|
| 10 | 1,335 | 465 | 870 | $3.48 |
| 50 | 6,677 | 465 | 6,212 | $24.85 |
| 100 | 13,355 | 465 | 12,890 | $51.56 |
| 250 | 33,388 | 465 | 32,923 | $131.69 |
| 500 | 66,776 | 465 | 66,311 | $265.24 |
| 1,000 | 133,553 | 465 | 133,088 | $532.35 |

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
| L25 | **Deploy role uses `PowerUserAccess`** plus project-scoped IAM. | Broad for a CI role. | Replace with a resource-scoped policy for production accounts. |
| L26 | **Fargate tasks run in public subnets** (outbound only, no inbound rules). | Some policies forbid public IPs. | Private subnets + NAT gateway (≈ $32/month more). |
| L27 | **No WAF**, single region, no multi-region failover. | Basic edge protection only. | Add AWS WAF (≈ $5+/month) and a second region if needed. |
| L28 | **Upstream config is baked into the image**: changing upstreams needs a deploy. | Minutes, not seconds. | CI deploys on merge; config could move to S3/SSM later. |
| L29 | DynamoDB items are limited to 400 KB: very large tool schemas or job arguments do not fit. | Rare; arguments are capped at 256 KB. | Keep large inputs in S3 and pass references. |
| L30 | Quarantined tools stay unavailable until an admin approves them. | Legitimate upstream changes need a human step. | `mcp-gateway tools list --quarantined` / `tools approve`; set `pin_schemas: false` to relax. |
| L31 | Gateway-side tenant isolation is logical (tenant field + policy), in one table and bucket. | Not a hard multi-tenant boundary. | Separate stacks/accounts for strict isolation. |
| L32 | `security.allow_http_webhooks: true` (set in the **local** `config/gateway.yaml` so webhooks can reach `http://localhost`) disables the https, allowlist and public-IP checks entirely. | Unsafe if copied to a deployed config. | `config/gateway.aws.yaml` sets it to `false`, and the gateway refuses to start with `backend=aws` if it is `true`. |

## 5. Verification status

| Check | Status |
|---|---|
| Unit, integration (moto), over-the-wire MCP and Lambda handler tests | 71 tests passing; end-to-end run against the live local server (search, describe, execute, trimming, long job, signed webhook, savings, 401 without key) (`make test`) |
| Lint (`ruff`) | clean |
| Retrieval gate | passing (recall@3 0.94 ≥ 0.90) |
| Container image | builds; Lambda handler answers `/health`, `tools/list` and `tools/call` under the Lambda runtime emulator; Fargate entry point imports |
| Terraform | written for AWS provider 6.x; `fmt`/`validate` run in CI (`ci.yml`). Not yet applied to a real account. |
| Real Claude benchmark (`--mode llm`) | loop verified with a scripted client; not run against the API (it costs money; run it manually) |
