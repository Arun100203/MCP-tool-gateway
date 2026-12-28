# MCP Gateway — Architecture, Flows and Development Decisions

> Audience: engineers who build, review or extend the gateway.
> Companion documents: [Deployment guide](02-deployment-guide.md) · [Features and limitations](03-features-and-limitations.md) · [Benefits](04-benefits.md) · [Local setup](05-local-development-and-testing.md) · [Testing and debugging](06-testing-and-debugging.md)

## 1. What this system is

Agents that connect to many MCP servers pay for every tool definition on **every** model request: 50 tools cost
about 6,000–7,000 input tokens per turn before the conversation starts, and 500 tools cost 60,000+. They also
choose tools worse when shown hundreds of near-duplicates.

The MCP Gateway sits between agents and the upstream MCP servers and exposes exactly **one** MCP tool,
`tool_gateway` (about 568 tokens). Through it an agent can:

1. **search** a central registry of every upstream tool (hybrid semantic + lexical ranking),
2. **describe** the input schema of the few tools it intends to use,
3. **execute** a tool through the gateway (validated, authorized, normalized, trimmed to a token budget),
4. run a short **code** script that calls read-only tools and returns only what it prints,
5. track **jobs** for tools that run for minutes or hours.

The gateway also measures what it saves (tokens and USD against direct exposure) and how well search picks the
tools agents actually run (hit@1/3/5, MRR), and ships an offline evaluation and benchmark harness.

It is designed for **very low cost on AWS**: fully serverless, scale-to-zero, no VPC/NAT, no always-on database
or cache. Idle cost is roughly $0–1/month; a $5 monthly budget alarm guards spend.

## 2. System context

```mermaid
flowchart LR
    subgraph Clients
        A1["Agent / IDE<br/>(Claude Code, Claude Desktop,<br/>custom MCP client)"]
        A2["Orchestrator<br/>(receives webhooks)"]
    end

    subgraph AWS["AWS account (serverless, scale-to-zero)"]
        APIGW["API Gateway HTTP API<br/>throttling"]
        AUTHZ["Authorizer Lambda<br/>API key check, 5 min cache"]
        API["Gateway Lambda<br/>MCP Streamable HTTP<br/>search · describe · execute · job"]
        DDB[("DynamoDB<br/>single table<br/>registry · jobs · keys · usage · cache")]
        S3[("S3<br/>search index · job results")]
        SSM[("SSM Parameter Store<br/>pepper · webhook secrets · upstream tokens")]
        BR["Bedrock<br/>Titan Text Embeddings v2"]
        SQS["SQS jobs queue<br/>+ DLQ"]
        WORKER["Worker Lambda<br/>jobs ≤ 10 min"]
        ECS["ECS Fargate RunTask<br/>jobs of any length"]
        SNS["SNS job events"]
        NOTIF["Notifier Lambda<br/>signed webhook"]
        SWEEP["Sweeper Lambda<br/>every 5 min"]
        SYNC["Sync Lambda<br/>every 6 h"]
        EB["EventBridge schedules"]
    end

    subgraph Upstreams["Upstream MCP servers"]
        U1["GitHub-like"]
        U2["Jira / Slack-like"]
        U3["Data warehouse"]
    end

    A1 -- "POST /mcp<br/>Authorization: Bearer mgw_…" --> APIGW
    APIGW --> AUTHZ
    APIGW --> API
    API <--> DDB
    API <--> S3
    API --> BR
    API --> SSM
    API -- "sync call ≤ 25 s" --> Upstreams
    API -- "async job" --> SQS
    SQS --> WORKER
    WORKER -- "short job" --> Upstreams
    WORKER -- "long/unknown job" --> ECS
    ECS --> Upstreams
    WORKER --> SNS
    ECS --> SNS
    SNS --> NOTIF
    NOTIF -- "POST + X-MGW-Signature" --> A2
    EB --> SWEEP
    EB --> SYNC
    SYNC --> Upstreams
    SYNC --> DDB
    SYNC --> S3
```

## 3. Components and code map

| Area | Module | Responsibility |
|---|---|---|
| MCP surface | `src/mcp_gateway/server.py` | The single `tool_gateway` tool with a hand-written compact schema; HTTP routes `/health`, `/v1/savings`, `/v1/admin/sync`, `/v1/jobs/{id}`; auth middleware; stateless Streamable HTTP app. |
| Core service | `gateway.py` | `GatewayService.handle`: rate limit → action → savings metering → audit. Search, describe, execute (sync/async routing), job operations, online selection accuracy. |
| Registry | `registry/sync.py`, `sanitize.py`, `compact.py` | Discover upstream tools, sanitize descriptions, detect tool poisoning, pin schema hashes ("rug-pull" detection), compact schemas for `describe`, count tokens, build and publish the index. |
| Search | `search/embeddings.py`, `index.py`, `intent.py`, `retriever.py` | Embedders (Bedrock Titan v2, hashing for dev, optional fastembed); hybrid index (exact cosine + BM25 + name match + action intent, fused with reciprocal rank fusion); index publishing to S3; optional Qdrant mirror. |
| Orchestration | `orchestration/planner.py` | Splits multi-intent queries ("find the failing build and then post to Slack") into sub-queries whose results are interleaved. |
| Upstreams | `upstream/manager.py` | Connects to upstream MCP servers over Streamable HTTP, SSE, stdio or in-process; secret header/env resolution; retries for safe calls; circuit breaker per server. |
| Execution | `execution/validator.py`, `normalizer.py` | JSON-Schema validation before any upstream call; one normalized result shape for every server; JSON-aware trimming to a token budget. |
| Jobs | `jobs/service.py`, `backends.py`, `webhook.py` | Job lifecycle, Lambda vs Fargate routing, heartbeats, cancel, sweeper, idempotency keys; SQS/SNS/ECS adapters and local equivalents; webhook signing, SSRF checks, delivery. |
| Security | `auth/__init__.py`, `logging.py`, `secrets.py` | API keys (peppered HMAC hashes), optional JWT (Cognito/any OIDC), RBAC policy, rate limiter, redaction, audit log, SSM secret resolution. |
| Metrics | `metrics/tokens.py`, `savings.py` | Token counting (heuristic or Anthropic `count_tokens`), per-call savings accounting, selection accuracy, reports. |
| Storage | `storage/base.py`, `memory.py`, `aws.py` | Store/BlobStore protocols; in-memory + filesystem for dev/tests; DynamoDB single table + S3 for AWS. |
| Wiring | `container.py`, `config.py` | Builds the object graph for `local` or `aws` backends from settings (`MGW_*` env vars) and `config/gateway*.yaml`. |
| Entry points | `entrypoints/aws.py`, `fargate_job.py`, `local.py`, `cli.py` | Six Lambda handlers, the Fargate job runner, the local uvicorn server, the `mcp-gateway` CLI. |
| Evaluation | `eval/retrieval_eval.py`, `eval/benchmark.py` | Offline retrieval accuracy with a CI gate; direct-vs-dynamic token/cost comparison (free simulation or real Claude runs). |
| Infrastructure | `infra/terraform/**`, `Dockerfile`, `.github/workflows/**` | Terraform bootstrap + module + dev/prod; one arm64 image for all runtimes; CI, deploy, LLM benchmark workflows. |

## 4. The single tool contract

Tool name `tool_gateway`. One required field, `action`:

| action | Inputs | Returns |
|---|---|---|
| `search` | `query` (1–500 chars), `top_k` (default 5, max 10), `include_schema` | Ranked tool cards `{tool, desc, score, flags}`; with `include_schema`, the top tool's compact schema inline. |
| `describe` | `tools` (≤ 3 ids) | Compact input schemas plus hints: `read_only`, `destructive`, `requires_confirm`, `expected_duration_s`. |
| `execute` | `tool`, `arguments`, `mode` (`auto`\|`sync`\|`async`), `confirm`, `idempotency_key`, `callback_url`, `max_tokens` | Normalized result `{ok, tool, content[], structured?, meta}` or a job handle `{job_id, status, eta_s, poll_after_s}`. |
| `job` | `job_id`, `op` (`status`\|`result`\|`cancel`) | Tiny status payload, the stored result (trimmed to budget), or the cancelled job. |

Typical agent conversation (two or three small calls instead of 50 tool definitions per turn):

```jsonc
// 1. search (with the top schema inline, saving a describe round trip)
{"action": "search", "query": "run a sql query on the warehouse", "include_schema": true}
// → {"results": [{"tool": "data.run_sql_query", "desc": "Run a read-only SQL query…", "score": 0.93,
//     "flags": ["read_only"]}, …], "top_schema": {"tool": "data.run_sql_query", "input_schema": {…}}}

// 2. execute
{"action": "execute", "tool": "data.run_sql_query", "arguments": {"sql": "select …", "limit": 50}}
// → {"ok": true, "tool": "data.run_sql_query", "content": [{"type": "json", "data": {…}}],
//    "meta": {"latency_ms": 41, "tokens": 512, "truncated": false}}
```

Errors are always `{"ok": false, "error": {"code", "message", "retryable"}, "hint"?}` with `isError: true` on the
MCP result, so agents can self-correct (`invalid_arguments`, `confirmation_required`, `timeout_retry_async`,
`tool_quarantined`, `rate_limited`, …).

## 5. Flows

### 5.1 Request and authentication

```mermaid
sequenceDiagram
    autonumber
    participant Ag as Agent (MCP client)
    participant GW as API Gateway (HTTP API)
    participant Az as Authorizer Lambda
    participant L as Gateway Lambda
    participant D as DynamoDB

    Ag->>GW: POST /mcp  Authorization: Bearer mgw_<id>_<secret>
    alt decision cached (same header, < 5 min)
        GW-->>GW: reuse allow/deny + context
    else not cached
        GW->>Az: headers
        Az->>D: GetItem KEY#<id>
        Az->>Az: HMAC-SHA256(pepper, key) == stored hash? revoked? expired?
        Az-->>GW: {isAuthorized, context: subject, tenant, roles, key_id}
    end
    GW->>L: event + authorizer context (Mangum → ASGI)
    L->>L: AuthMiddleware → Principal (contextvar)
    L->>D: rate-limit window ++ (tenant, key, minute)
    L->>L: tool_gateway handler → GatewayService.handle
    L->>D: usage counters (ADD), audit log line
    L-->>Ag: JSON-RPC result (application/json, stateless)
```

* API keys look like `mgw_<keyid>_<secret>`. Only `HMAC-SHA256(pepper, key)` is stored; the pepper lives in SSM,
  so a leaked table does not leak usable keys. Comparison uses `hmac.compare_digest`.
* Locally (no API Gateway) the same `Authenticator` runs inside the app and also accepts `x-api-key`.
* Optional JWT mode validates RS256 tokens from any OIDC issuer (e.g. Cognito) and maps claims to tenant/roles.
* `/health` is public; everything else needs a principal. `/v1/admin/*` needs a role with `admin: true`.

### 5.2 Registry sync and tool-poisoning defense

```mermaid
flowchart TD
    T["Trigger: EventBridge (6 h), POST /v1/admin/sync,<br/>mcp-gateway sync, deploy pipeline"] --> L["For each enabled upstream"]
    L --> C["Connect (http / sse / stdio / in-process)<br/>resolve ssm:/env: headers"]
    C -->|"fails"| K["Keep previous records for this server<br/>(one bad upstream never empties the catalog)"]
    C --> LT["tools/list (paginated, 3 attempts)"]
    LT --> R["For each tool: build ToolRecord"]
    R --> S1["Sanitize description<br/>strip HTML/comments/zero-width, cap 1,200 chars"]
    S1 --> S2{"Suspicious patterns?<br/>'ignore previous', read ~/.ssh,<br/>exfiltrate, hidden tags…"}
    S2 -->|yes| Q["Quarantine (not searchable, not executable)"]
    S2 -->|no| S3{"Pinned schema hash changed?<br/>(rug-pull)"}
    S3 -->|yes| Q
    S3 -->|no| OK["Active record<br/>flags from annotations + config overrides<br/>token counts (full / card)"]
    Q --> AP["Admin reviews → mcp-gateway tools approve &lt;id&gt;"]
    AP --> OK
    OK --> IDX["Build index: reuse vectors for unchanged (id, hash),<br/>embed only new/changed tools"]
    IDX --> PUB["Publish index.npz to S3 (+ optional Qdrant upsert)"]
    PUB --> W["Gateway Lambdas reload when the S3 ETag changes<br/>(checked every 60 s)"]
```

### 5.3 Search

```mermaid
sequenceDiagram
    autonumber
    participant Ag as Agent
    participant G as GatewayService
    participant C as Cache (DynamoDB TTL)
    participant P as Planner
    participant I as IndexManager
    participant E as Embedder (Titan v2)

    Ag->>G: search "find the failing CI build and then notify the team on slack"
    G->>C: get search:{policy}:{k}:{index size}:{query}
    alt hit (≤ 5 min old)
        C-->>G: cached ranked ids
    else miss
        G->>P: split_query → ["find the failing CI build", "notify the team on slack"]
        loop each sub-query
            G->>I: search(sub-query, allowed = tools this principal may see)
            I->>E: embed query (memory LRU → DynamoDB 7-day cache → Bedrock)
            I->>I: cosine over all vectors (exact, numpy)
            I->>I: BM25 over tokenized name+description+params
            I->>I: + name overlap + action-intent agreement
            I->>I: reciprocal rank fusion → score 0..1
        end
        G->>G: interleave sub-query results, dedupe, top_k
        G->>C: put (TTL 300 s)
    end
    G->>C: remember last 3 result lists for (tenant, subject), 15 min (selection accuracy)
    G-->>Ag: cards (+ top_schema if include_schema)
```

Ranking details (`search/index.py`):

| Signal | Weight | Why |
|---|---|---|
| Vector similarity rank (exact cosine) | 1.0 | Semantic match ("notify the team" → send message). |
| BM25 rank | 0.8 | Exact terms, ids, product names the embedder may blur. |
| Name-token overlap | 0.6 | Tool names are the densest signal (`create_issue`). |
| Action-intent agreement | 0.5 | Tool names are `verb_noun`; matches "list…/which…" to `list_*`, "open a…/file a…" to `create_*`, with partial credit between read verbs (search ≈ list ≈ get). |

Fusion uses RRF with k = 60, normalized by the best achievable score so `score` is comparable across queries.
Permission filtering happens **before** ranking, so a principal never sees (or pays tokens for) tools it cannot run.

### 5.4 Execute (synchronous path and routing decision)

```mermaid
flowchart TD
    X["execute(tool, arguments, mode)"] --> V1{"Tool visible to principal?<br/>not quarantined / disabled"}
    V1 -->|no| E1["not_found / forbidden / tool_quarantined"]
    V1 -->|yes| D{"destructive?"}
    D -->|yes| D2{"role allow_destructive<br/>and confirm=true?"}
    D2 -->|no role| E2["forbidden"]
    D2 -->|no confirm| E3["confirmation_required<br/>(agent must ask the user)"]
    D -->|no| VAL
    D2 -->|yes| VAL["Validate arguments (JSON Schema 2020-12, ≤ 256 KB)"]
    VAL -->|invalid| E4["invalid_arguments + hint (≤ 5 messages)"]
    VAL --> SEL["Record selection accuracy<br/>(rank of tool in recent searches)"]
    SEL --> R{"mode=async, or callback_url,<br/>or expected duration &gt; 20 s?<br/>(config or learned p90)"}
    R -->|yes| JOB["Submit job (see 5.5)"]
    R -->|no| CALL["Call upstream, 25 s limit<br/>retries only if read-only/idempotent<br/>circuit breaker per server"]
    CALL -->|ok| N["Normalize → trim to token budget (default 2,000)<br/>record duration"]
    CALL -->|timeout| TO{"read-only or idempotent?"}
    TO -->|yes| JOB2["Record as slow; re-run as job automatically"]
    TO -->|no| E5["timeout_retry_async<br/>(may have run upstream; never re-run silently)"]
    N --> OUT["{ok, tool, content, structured?, meta{tokens, truncated, latency_ms}}"]
```

Why the decision is made **before** calling: a Lambda cannot hand an in-flight HTTP request over to a background
worker. The gateway therefore predicts duration from config (`expected_duration_s`) or from learned history
(p90 after 10 runs, max after 3), and a timeout teaches it: the tool is recorded as slow, so the next call goes
async automatically.

### 5.5 Long-running jobs (minutes to hours)

```mermaid
sequenceDiagram
    autonumber
    participant Ag as Agent
    participant L as Gateway Lambda
    participant D as DynamoDB
    participant Q as SQS jobs
    participant W as Worker Lambda
    participant F as Fargate task
    participant U as Upstream MCP
    participant S as S3
    participant N as SNS → Notifier

    Ag->>L: execute export_report (expected 20 min), idempotency_key, callback_url?
    L->>D: claim IDEM#tenant#key (conditional put) → new job, status QUEUED
    L->>Q: SendMessage {job_id}
    L-->>Ag: {job_id, status: QUEUED, eta_s: 1200, poll_after_s: 400}
    Q->>W: batch of 1
    W->>D: job still QUEUED? (guards SQS redelivery)
    alt expected ≤ 10 min (known)
        W->>U: call tool (heartbeat every 30 s)
    else unknown or > 10 min
        W->>F: ecs:RunTask (MGW_JOB_ID), status DISPATCHED
        F->>D: RUNNING, heartbeat every 30 s, progress
        F->>U: call tool (no time limit, max_runtime cap)
    end
    U-->>F: result
    F->>S: results/{tenant}/{job_id}.json
    F->>D: SUCCEEDED + 1-line summary
    F->>N: job.succeeded
    N-->>Ag: (if callback_url) signed webhook with presigned result_url
    Ag->>L: job op=status (after poll_after_s)
    L-->>Ag: {status: SUCCEEDED, summary}
    Ag->>L: job op=result
    L->>S: get result → trim to budget
    L-->>Ag: normalized result
```

Job states:

```mermaid
stateDiagram-v2
    [*] --> QUEUED: submit (idempotent)
    QUEUED --> DISPATCHED: Fargate task started
    QUEUED --> RUNNING: Lambda worker
    DISPATCHED --> RUNNING: task heartbeat
    RUNNING --> SUCCEEDED
    RUNNING --> FAILED: tool error / exception
    RUNNING --> TIMED_OUT: max_runtime exceeded
    RUNNING --> INTERRUPTED: heartbeat stale / SIGTERM (Spot-like stop, deploy)
    QUEUED --> INTERRUPTED: not dispatched in 15 min
    DISPATCHED --> INTERRUPTED: task never started
    QUEUED --> CANCELLED: job op=cancel
    DISPATCHED --> CANCELLED
    RUNNING --> CANCELLED: heartbeat loop sees cancel → stops call, ecs:StopTask
    SUCCEEDED --> [*]
    FAILED --> [*]
    TIMED_OUT --> [*]
    INTERRUPTED --> [*]
    CANCELLED --> [*]
```

**What exactly happens when a tool needs more than 30 minutes** (e.g. `run_backfill`, 45 min):

| Time | What happens |
|---|---|
| t = 0 s | Agent calls `execute`. Expected duration (config 2,700 s) > 20 s → job created (QUEUED), message on SQS. Agent receives `job_id`, `eta_s: 2700`, `poll_after_s: 600` (ETA/3, clamped 15–600 s) in < 1 s. The agent's turn ends; no connection stays open. |
| t ≈ 1 s | Worker Lambda takes the message. Duration unknown or > 10 min → `ecs:RunTask` (Fargate, 0.5 vCPU/1 GB, public subnet, no inbound access). Status DISPATCHED. Worker exits (billed ~1 s). |
| t ≈ 30–60 s | Container starts, sets RUNNING, starts heartbeats (every 30 s) and calls the upstream tool with the job's `max_runtime_s` (default 1 h, hard cap 4 h). Progress notifications from the upstream are saved (throttled to one write per 5 s). |
| t = 10, 20, 30 min | Agent polls `job op=status` (or does nothing and waits for the webhook). Each poll is one small, cheap call returning status, progress, message and a fresh `poll_after_s`. |
| t ≈ 45 min | Tool returns. Result → S3 (`results/…`, kept 7 days); status SUCCEEDED with a one-line summary; `job.succeeded` event on SNS. If a `callback_url` was given, the notifier POSTs a signed webhook with a 15-minute presigned `result_url`. The task exits; Fargate billing stops (≈ $0.015 for 45 min). |
| any time | `job op=cancel` → CANCELLED; the heartbeat loop stops the upstream call and the task is stopped. If the task dies (no heartbeat for 3 min) the sweeper marks INTERRUPTED and emits `job.interrupted`. If `max_runtime_s` passes, the sweeper marks TIMED_OUT and stops the task. |

### 5.6 Webhook delivery

```mermaid
sequenceDiagram
    participant J as Job runner
    participant T as SNS topic
    participant N as Notifier Lambda
    participant P as SSM
    participant R as Receiver (orchestrator)

    J->>T: Publish JobEvent, attribute has_callback=yes|no
    T->>N: only has_callback=yes (subscription filter policy)
    N->>N: presign result_url (15 min)
    N->>P: webhook secret for tenant
    N->>N: re-check URL, resolve DNS, require public IPs, pin the IP
    N->>R: POST JSON body, X-MGW-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "t.body")>, X-MGW-Delivery-Id
    alt 2xx
        R-->>N: ok
    else error / timeout
        N-->>N: raise → Lambda async retry (2 retries) → on-failure DLQ (alarm)
    end
```

At submit time the callback URL must be `https`, have a host in the tenant's `webhook_domains` allowlist, carry no
credentials, and resolve only to public IPs (loopback, private, link-local and metadata ranges are rejected).
At send time the notifier repeats all of these checks and connects to the exact IP it checked (TLS is still
verified against the hostname), so a DNS change after submit cannot redirect the webhook (DNS rebinding).
Redirects are not followed. Receivers verify the signature, reject timestamps older than 5 minutes, and drop
repeats of `X-MGW-Delivery-Id` (`<job_id>:<event>`, identical on retries).

### 5.7 Sweeper

Every 5 minutes: for each active job — RUNNING with a heartbeat older than 180 s → INTERRUPTED; running longer
than `max_runtime_s` → TIMED_OUT and `ecs:StopTask`; QUEUED/DISPATCHED for more than 15 min → INTERRUPTED. Each
change emits an event (and a webhook if requested). Active jobs are indexed under a single `ACTIVE` partition so
the sweep is one query, not a table scan.

### 5.8 Token accounting and selection accuracy

```mermaid
flowchart LR
    C["Each tool_gateway call"] --> K{"kind"}
    K -->|execute| E["direct = definitions of all tools visible to the caller + full result<br/>dynamic = gateway definition + trimmed response"]
    K -->|job submit| J["direct = visible definitions (the call would have happened)<br/>dynamic = gateway definition + job handle"]
    K -->|job result| R["direct = full result<br/>dynamic = trimmed result"]
    K -->|search / describe / status / cancel| O["direct = 0 (pure overhead of discovery)<br/>dynamic = gateway definition + response"]
    E & J & R & O --> U["Daily counters per tenant (DynamoDB ADD):<br/>direct, dynamic, saved, discovery overhead,<br/>saved by trimming, saved USD, saved USD vs prompt-cached direct"]
```

* "Visible definitions" counts only tools the caller's roles allow, i.e. what a direct connection would really load.
* USD uses the configured price table (default model `claude-opus-5-5`, $4/$20 per MTok) and is also reported
  against a prompt-cached direct baseline (cache reads at 0.1×), so savings are not overstated.
* Token counts come from a fast heuristic by default. With `MGW_TOKEN_COUNTER=anthropic` the registry sync uses the
  Anthropic `count_tokens` endpoint (cached by content hash) for exact tool-definition sizes. `tiktoken` is not
  used: it is a different tokenizer and undercounts Claude tokens.
* **Online selection accuracy:** each search stores the ranked ids (last 3 searches per caller, 15 min). When the
  caller executes a tool, the gateway records the rank at which search had offered it: hit@1/3/5 and MRR.
  Executions not preceded by a matching search count as misses, separately reported.

Reports: `GET /v1/savings?days=7` (callers see their tenant; admins can pass `tenant=*`) and
`mcp-gateway savings`.

## 6. Data layout

DynamoDB single table `pk`/`sk`, with a JSON `doc` attribute and an `expires_at` TTL attribute.

| Item | pk | sk | Notes |
|---|---|---|---|
| Tool record | `TOOL` | `<server>.<tool>` | Sanitized description, schema, flags, hashes, token counts. |
| Job | `JOB#<id>` | `JOB` | Optimistic locking (`ver`), conditional state transitions. |
| Active job index | `ACTIVE` | `<job id>` | Removed on terminal state; sweeper reads one partition. |
| Tenant job list | `TJOBS#<tenant>` | `<created>#<id>` | `jobs list`. |
| Idempotency | `IDEM#<tenant>#<key>` | `I` | Conditional put; TTL 24 h. |
| API key | `KEY#<id>` | `K` | Hash only; revoked flag; expiry. |
| Usage | `USAGE#<tenant>` | `DAY#<yyyy-mm-dd>` | Atomic numeric `ADD`s. |
| Cache | `CACHE#<key>` | `C` | Search results, describe payloads, query embeddings, last searches. TTL. |
| Rate window | `RATE#<tenant:key:minute>` | `W` | Atomic counter, TTL. |
| Duration stats | `STATS#<tool>` | `D` | Last 50 durations → p90 for routing. |

S3: `index/tool-index.npz` (vectors + metadata, ETag-versioned), `results/<tenant>/<job>.json` (expire after 7 days).

## 7. Development decisions

Each decision lists the alternatives considered and the trade-off accepted.

| # | Decision | Alternatives considered | Why | Trade-off accepted |
|---|---|---|---|---|
| D1 | **Fully serverless** (API Gateway HTTP API + Lambda + DynamoDB on-demand + S3) | ECS/Fargate service, EC2, App Runner | Scale-to-zero: idle cost ≈ $0. Pay per request; no patching. | Cold starts (~1–3 s on a new container); 30 s sync limit; per-call upstream connections. |
| D2 | **DynamoDB single table** instead of Aurora PostgreSQL + pgvector | Aurora Serverless v2 (min ≈ $40+/month), RDS | No idle cost, no VPC, millisecond key lookups for every access pattern we need. | No ad-hoc SQL; vectors are not stored in DynamoDB (see D3). |
| D3 | **Exact in-memory vector search** over an index file in S3 | pgvector, OpenSearch Serverless (≈ $350/month min), Pinecone, S3 Vectors | A tool catalog is small (hundreds to tens of thousands). Exact cosine over 10k × 512 floats is ~1 ms in numpy; the file (≈ 20 MB at 10k tools) loads once per Lambda container. Zero extra cost, zero extra service. | Index size bounded by Lambda memory; above ~50k tools use the optional Qdrant mirror (free cloud tier works) — already supported, with fallback to local search. |
| D4 | **Hybrid ranking with RRF** (vector + BM25 + name + action intent) | Pure embeddings, LLM re-ranker | Tool names/ids and verbs matter; RRF is robust to score scales and needs no training. An LLM re-ranker would add latency and per-call cost. | Hand-set weights; evaluated with the offline harness and gated in CI. |
| D5 | **Bedrock Titan Text Embeddings v2** in AWS; **hashing embedder** for dev/tests | OpenAI/Cohere APIs, self-hosted models | Same cloud, IAM auth, no new vendor or key; ~$0.02 per million tokens; query embeddings are cached. Hashing needs no network, so tests and CI are deterministic and free. | Titan needs model access enabled per region; the hashing embedder is lexical (documented accuracy is a floor, not the production number). |
| D6 | **One MCP tool with five actions** | Three tools (search/describe/execute), many proxied tools | Smallest constant definition cost (~568 tokens) and one place to apply policy. `include_schema` folds describe into search for the common case. | Agents need one extra call per tool (search) compared with direct exposure; the benchmark accounts for it. |
| D7 | **Hand-written compact input schema** for `tool_gateway` | SDK-generated schema from the function signature | The generated schema (anyOf/null/title noise) costs about twice the tokens on every request. | Must be kept in sync with the handler by hand (covered by tests). |
| D8 | **Stateless Streamable HTTP with JSON responses** | Stateful sessions, SSE streaming | Any Lambda can serve any request; no sticky sessions or session store. | No server→client notifications (progress, sampling, elicitation) on the gateway connection; long work is reported through jobs and webhooks instead. |
| D9 | **API Gateway HTTP API + Lambda authorizer with a 5-min cache** | REST API ($3.50/M), Lambda Function URL, Cognito-only | HTTP API is the cheapest gateway with throttling; the cached authorizer keeps auth cost near zero and rejects bad keys before the app Lambda runs. Function URLs have no throttling or authorizer. | A revoked key keeps working for up to 5 minutes (cache) — documented; set the TTL to 0 for instant revocation at higher cost. Clients must send `Authorization: Bearer`. |
| D10 | **SQS → worker Lambda → (optional) Fargate RunTask** for jobs | Step Functions, AWS Batch, an always-on worker service | No idle cost; SQS gives retries and a DLQ; Lambda covers short jobs cheaply; Fargate removes the 15-minute limit only when needed (no service, one-off tasks). | Fargate start-up adds 30–60 s; one container per long job. |
| D11 | **Fargate in default-VPC public subnets** with a public IP, no inbound rules | Private subnets + NAT gateway (≈ $32/month + data), VPC endpoints | Avoids the single largest fixed cost in typical AWS designs. The security group allows no inbound traffic. | Tasks have public IPs (outbound only). Use private subnets + NAT if policy requires it. |
| D12 | **Polling with ETA hints + optional signed webhooks via SNS → Lambda** | Keep the MCP request open, MCP progress notifications, EventBridge API destinations | Agents' turns end immediately; any orchestrator can be resumed by a webhook. SNS filter policy means jobs without a callback cost nothing extra. | Webhook retries are Lambda's async retries (2) then a DLQ — fewer than a dedicated retry schedule (originally planned 1 m/5 m/30 m); monitored by an alarm. |
| D13 | **Duration prediction + learning** to choose sync vs async before calling | Always async, always sync | Fast tools stay one round trip; slow tools never hit the 30 s wall twice. | First timeout of an unknown non-read-only tool returns `timeout_retry_async` (cannot be safely re-run automatically). |
| D14 | **Security at the registry**: sanitize, quarantine suspicious descriptions, pin schema hashes, admin approval | Trust upstream metadata | Tool descriptions are prompt input to every agent; poisoning and silent "rug-pull" changes are known MCP attack paths. | Legitimate description changes need an approval step. |
| D15 | **Destructive tools require `confirm=true` and a role that allows them** | Rely on the agent | Upstream `destructiveHint` becomes enforcement, not a hint; the error text tells the agent to ask the user. | One extra round trip for destructive actions. |
| D16 | **Rule-based orchestration** (query splitter) instead of LangGraph or an LLM planner | LangGraph, LLM decomposition | The gateway's job is retrieval and execution; planning stays in the calling agent. A small splitter fixes the common multi-intent search case without dependencies or per-call LLM cost. | English-centric patterns; complex plans are the agent's responsibility. |
| D17 | **Heuristic token counter by default; Anthropic `count_tokens` optional** | tiktoken; always call `count_tokens` | Metering must not add latency or cost per call; sync-time exact counting is available. tiktoken is not Claude's tokenizer. | Per-call savings are estimates (≈ ±15%); exact for tool definitions when `count_tokens` is enabled. |
| D18 | **Terraform** (bootstrap + module + envs), **S3-native state locking** | CloudFormation/SAM, CDK; DynamoDB lock table | Requested; portable; `use_lockfile` removes the lock table. | Terraform ≥ 1.10 required. |
| D19 | **GitHub Actions with OIDC** instead of Jenkins | Jenkins on EC2 | No server to run or pay for (a small Jenkins host is ≈ $15–30/month); no long-lived AWS keys. | Tied to GitHub; arm64 builds use QEMU on standard runners (slower builds, no extra cost). |
| D20 | **One arm64 container image** for six Lambdas and the Fargate runner | Zip packages per function | numpy + mcp exceed comfortable zip sizes; one artifact means identical code everywhere; Graviton is ~20% cheaper. | Image cold starts are slightly slower than small zips. |
| D21 | **Gateway config baked into the image** (`config/gateway.aws.yaml`) | Config in SSM/S3, a config UI | Versioned with code, reviewed in PRs, deployed atomically. | Changing upstreams requires a deploy (minutes via CI). Secrets never go in the file (use `ssm:` refs). |
| D22 | **Valkey/ElastiCache dropped** in favor of Lambda memory + DynamoDB TTL cache | Valkey Serverless (≈ $6+/month min) or a node | The cache hit path is already fast; DynamoDB TTL items cost fractions of a cent and need no VPC. | Cache reads cost a DynamoDB read (~1 ms) instead of sub-ms. |
| D23 | **MCP Python SDK 2.x (`MCPServer`, `Client`)** | FastMCP 1.x API, a hand-rolled JSON-RPC server | Current SDK; same client works for HTTP, SSE, stdio and in-process upstreams. | 2.x renamed APIs; pinned `mcp>=2.4,<3`. |
| D24 | **ASGI lifespan started once per Lambda container** | Mangum's per-invocation lifespan | The MCP session manager can only be started once per instance; per-invocation startup fails on the second request. | Shutdown hooks never run in Lambda (the container is discarded) — nothing relies on them. |
| D25 | **Our own small interpreter for `action=code`** | `exec` with restrictions; Lambda MicroVM/Fargate per script; a WASM or Node sandbox | Restricted `exec` is known to be escapable. A separate VM adds cost and start-up time. An allowlist interpreter needs no new AWS resource or dependency. | A small language, and weaker isolation than a VM, so only read-only tools may be called. |
| D26 | **People's own tokens in DynamoDB, encrypted by the application** (AES-256-GCM, key in SSM) | One SSM parameter per person; Secrets Manager ($0.40 per secret per month); a KMS key ($1/month) | No new AWS permissions or cost, and no 4 KB limit. The owner, server and host are part of the encryption, so a record copied to another person does not decrypt. | An AWS administrator who can read SSM and DynamoDB can decrypt them. |
| D27 | **OAuth is finished by an authenticated call, not by the callback page** | Exchange the code in the callback | Otherwise a victim who opens an attacker's sign-in link would connect their account to the attacker's identity. | The `/connect` tab must stay open during sign-in. |
| D28 | **Cognito user accounts for people**, keys for scripts | Company login (SAML/OIDC) only; Auth0 or WorkOS | Free to 10,000 users a month, no IT approval needed, and a company login can be added to the same pool. | People have one more password, and leavers must be removed by hand. |
| D29 | **The authorizer lets an invalid login token through without an identity, and the app answers 401** | Deny in the authorizer | API Gateway turns a denial into 403, but MCP clients renew an expired login only after 401. The app verifies the token itself, so nothing is trusted. | Such requests start the API Lambda; the stage throttle limits them. |

## 8. Security model

| Threat | Control |
|---|---|
| One person reaching another's upstream account | Credential looked up only by the authenticated tenant + subject; no shared fallback; shared secret headers dropped; jobs visible only to their owner, not to admins. |
| Stolen API key | Peppered HMAC hashes only; revocation and expiry; per-key rate limits; audit log with key id; keys never logged (redaction). |
| Unauthorized tool use | Role/tenant allow/deny globs (deny wins), checked before search ranking and again at execute. |
| Destructive action by a confused agent | `destructive` flag → role permission + explicit `confirm=true`. |
| Tool poisoning / prompt injection in descriptions | Sanitization, suspicious-pattern quarantine, length cap, admin approval. |
| Upstream "rug pull" (schema/description changed after approval) | Schema hash pinning → quarantine until approved. |
| Malformed or oversized arguments | JSON Schema validation and 256 KB limit before any upstream call. |
| SSRF through webhooks | https only, per-tenant domain allowlist, public-IP resolution check, no redirects, no credentials in URL. |
| Webhook spoofing | HMAC-SHA256 signatures with timestamp; per-tenant secrets in SSM. |
| Secrets leakage | SSM SecureString; `ssm:`/`env:` references in config; log redaction for keys, bearer tokens, AWS keys, `sk-ant` keys, GitHub tokens. |
| Cost abuse / runaway agents | API Gateway throttling, per-tenant rate limits, daily invocation alarm, $5 budget alerts, reserved-concurrency kill switch. |
| Data exposure in storage | S3 private, encrypted, TLS-only policy, results expire in 7 days; DynamoDB encrypted at rest; results scoped by tenant. |
| Excess AWS permissions | One IAM role per function with only the actions it uses; Fargate task role separate from the execution role. |

## 9. Configuration reference (most used)

Settings are `MGW_*` environment variables (see `src/mcp_gateway/config.py` for all).

| Setting | Default | Meaning |
|---|---|---|
| `MGW_BACKEND` | `local` | `local` (memory/filesystem or DynamoDB Local) or `aws`. |
| `MGW_CONFIG_PATH` | `config/gateway.yaml` | Upstreams, roles, tenants, pricing, security switches. |
| `MGW_AUTH_MODE` | `api_key` | `api_key`, `jwt`, `both`, `disabled` (local only). Terraform sets `both`: keys and logins. |
| `MGW_USER_TOKEN_KEY_REF` | `env:MGW_USER_TOKEN_KEY` | Key that encrypts people's own tokens (32+ characters). Changing it makes everyone reconnect. |
| `MGW_PUBLIC_URL` | local address | Where browsers reach the gateway; set by Terraform. |
| `MGW_JWT_ISSUER`, `MGW_JWT_AUDIENCE` | – | Login issuer and accepted client ids (comma-separated); set by Terraform. |
| `MGW_LOGIN_URL`, `MGW_LOGIN_WEB_CLIENT_ID` | – | Add "Sign in to the gateway" to `/connect`; set by Terraform. |
| `MGW_EMBEDDER` | `hashing` | `bedrock` in AWS; `fastembed` optional. |
| `MGW_VECTOR_STORE` | `memory` | `qdrant` to mirror the index to Qdrant. |
| `MGW_SYNC_TIMEOUT_S` | `25` | Sync execute limit (API Gateway allows 30 s). |
| `MGW_LAMBDA_JOB_MAX_S` | `600` | Jobs expected longer than this go to Fargate. |
| `MGW_DEFAULT_MAX_RUNTIME_S` / `MGW_HARD_MAX_RUNTIME_S` | `3600` / `14400` | Job runtime default and ceiling. |
| `MGW_RESPONSE_TOKEN_BUDGET` | `2000` | Default trim budget for results. |
| `MGW_CODE_ENABLED` / `MGW_CODE_TIMEOUT_S` / `MGW_CODE_MAX_CALLS` / `MGW_CODE_MAX_STEPS` | `true` / `20` / `20` / `200000` | Limits for `action=code`. |
| `MGW_TOKEN_COUNTER` | `estimate` | `anthropic` for exact tool-definition counts at sync. |

Per-tool overrides in YAML: `expected_duration_s`, `max_runtime_s`, `idempotent`, `disabled`, `tags`, `search_hints`.

## 10. Repository layout

```
src/mcp_gateway/        application package (see §3)
examples/mcp_servers/   three sample upstream servers (47 tools, incl. long-running ones)
config/                 gateway.yaml (local), gateway.aws.yaml (baked into the image)
tests/                  unit, moto (AWS), over-the-wire MCP, Lambda handler, eval tests
eval/                   datasets, retrieval_eval.py, benchmark.py, reports/
infra/terraform/        bootstrap/, modules/gateway/, envs/dev, envs/prod
.github/workflows/      ci.yml, deploy.yml, eval.yml
docs/                   these documents
```
