# MCP Gateway — Benefits of this Architecture

> Why put one search-and-execute tool in front of every MCP server, and why build it serverless.
> Details and caveats: [Features and limitations](03-features-and-limitations.md)

## 1. In one paragraph

Agents stop paying for tools they do not use. Instead of loading every tool definition from every MCP server
into every model request, they carry a single ~568-token tool and pull in only the two or three tools a task
needs. On the sample 47-tool catalog this cut model input tokens by 57% and cost by 51% (76% with prompt
caching), and the saving grows linearly with the catalog: at 500 tools it is ~66,000 tokens per request. The
gateway itself costs almost nothing to run: it scales to zero, has no servers or databases to keep warm, and is
capped by a $5 budget alarm.

## 2. Token and cost reduction

### 2.1 Where the savings come from

| Source | Mechanism | Typical effect |
|---|---|---|
| Tool definitions | One constant gateway definition instead of N upstream definitions on every turn | 6,300 → 568 tokens per turn at 47 tools; 66,800 → 568 at 500 tools |
| Discovery | Search returns compact cards (id, one-line description, flags), not schemas | A few hundred tokens per search |
| Schemas on demand | Only the chosen tool's schema, compacted (`$schema`, titles, examples removed; optional `T \| null` parameters shown as `T`) | 6% smaller on the sample's already-clean schemas; more for generators that emit titles and `$schema` |
| Result trimming | JSON-aware trimming to a budget (default 2,000 tokens) with "N more items" markers | Large query results: thousands of tokens → ≤ 2,000 |
| Code action | A sandboxed script filters or joins results; only its output reaches the model | 3,770 → 109 tokens in a real six-call GitHub example |
| Long jobs | Job handles and short status payloads instead of keeping huge results in context | Result fetched once, trimmed, only when needed |
| Visibility | Callers never see tools their role cannot use | Fewer, more relevant candidates |

### 2.2 Growth with catalog size

```mermaid
xychart-beta
    title "Tool-definition tokens per model request"
    x-axis "Tools available" [10, 50, 100, 250, 500, 1000]
    y-axis "Tokens" 0 --> 140000
    bar [1335, 6677, 13355, 33388, 66776, 133553]
    line [568, 568, 568, 568, 568, 568]
```

Bars: direct exposure (grows with every tool added). Line: the gateway (constant).
At Claude Opus 5.5 input prices ($4/MTok) that is **$0.26 saved per request at 500 tools** before any
conversation history. Agent loops send this on every turn, so a 10-turn task saves ~10× that.

### 2.3 Benchmark on the sample catalog (8 tasks)

| Strategy | Cost | Saving vs direct |
|---|---|---|
| Direct exposure | $0.677 | — |
| Direct + prompt caching | $0.363 | 46% |
| Gateway | $0.332 | 51% |
| Gateway + prompt caching | $0.163 | 76% |

The gateway beats direct exposure **even when the direct setup uses prompt caching**, and the two techniques
combine. Caching makes repeated definitions cheaper; the gateway removes them.

### 2.4 Cheap to run

| Scenario | Approximate AWS cost / month |
|---|---|
| Idle (no traffic) | $0–1 (alarms, ECR storage, a few scheduled invocations) |
| 100,000 gateway calls | ≈ $1–2 (Lambda + API Gateway + DynamoDB + logs) |
| 1,000,000 gateway calls | ≈ $7–12 |
| One 45-minute long job on Fargate (0.5 vCPU, 1 GB) | ≈ $0.015 |

The gateway's cost per call (≈ $0.000006) is several thousand times smaller than the model tokens it saves per
call at typical catalog sizes, so the gateway pays for itself on the first request of the day.

## 3. Better tool selection

* **Smaller choice sets.** The model chooses among ~5 relevant candidates instead of dozens or hundreds of
  similar tools (`create_issue` vs `create_ticket` vs `add_issue_comment`), which reduces wrong-tool calls.
* **Relevance ranking built for tools.** Hybrid ranking combines semantic similarity with exact names, BM25 and
  the requested action (list / get / create / delete…), so "which PRs need review" ranks `list_pull_requests`
  above `review_pull_request`.
* **Multi-step requests** ("find the failing build and then notify Slack") are split so each step finds its tool.
* **Measured, not assumed.** Offline evaluation (top-1, recall@k, MRR, nDCG) gates every change in CI, and the
  live system reports hit@1/3/5 and MRR from real search→execute pairs.

## 4. One governed entry point to every tool

| Without a gateway | With the gateway |
|---|---|
| Every agent holds credentials for every MCP server | Upstream credentials stay in SSM; agents hold one revocable gateway key |
| Each server's own (or no) access control | Central roles and tenants with allow/deny rules, applied before search |
| Destructive tools are a hint to the model | Destructive tools require a permitted role and explicit `confirm=true` |
| Tool descriptions flow unchecked into prompts | Sanitized; suspicious descriptions quarantined; schema changes pinned and approved |
| Logs scattered across servers | One audit trail: who called which tool, outcome, latency (arguments redacted to keys) |
| Each server returns its own result format | One normalized result shape and one error format |
| Adding a server means reconfiguring every agent | Add it once to the gateway config; every agent can find it through search |

## 5. Long-running work done right

* Agents never hold a connection open: slow tools return a job handle in under a second.
* Jobs of any length: Lambda for short ones, Fargate on demand for long ones, no always-on workers.
* Polling with ETA-based hints, or signed webhooks to resume an orchestrator when the job ends.
* Safe by design: idempotency keys prevent duplicate runs, heartbeats and a sweeper catch lost work, cancel
  stops the upstream call, and runtimes are capped.
* The gateway learns which tools are slow and routes them to jobs automatically.

## 6. Low operational burden

* **No servers, no patching, no capacity planning**: managed services only; scale-to-zero.
* **No VPC/NAT** to design or pay for.
* **Guard rails on spend**: $5 budget alerts (50%, 80%, forecast 100%), invocation and error alarms, DLQ alarms,
  API throttling and a one-setting kill switch.
* **Reproducible infrastructure**: Terraform for everything; dev and prod from the same module.
* **Keyless CI/CD**: GitHub Actions deploys through OIDC; immutable images tagged by commit; rollback by
  redeploying a previous commit.

## 7. Developer experience

* **Same code locally and in AWS**: `make dev` runs the identical app with in-memory storage and in-process
  sample servers; DynamoDB Local via `make compose`.
* **Fast, free, deterministic tests**: 300 tests (unit, moto-backed AWS adapters, real MCP client over HTTP,
  Lambda handler) in about 5 seconds; no cloud account needed.
* **Built-in evidence**: `mcp-gateway eval` and `mcp-gateway bench` produce JSON + HTML reports for reviews and
  cost discussions; the LLM benchmark measures billed usage with real Claude runs on demand.
* **Works with any MCP client**: Claude Code, Claude Desktop, custom agents using the MCP SDK.

## 8. Who benefits

| Role | Benefit |
|---|---|
| Finance / leadership | Lower model spend that grows with the tool catalog, visible in a savings report with USD figures |
| Platform / security teams | One governed, audited entry point; credentials out of agents; tool-poisoning defenses |
| Agent developers | One endpoint, one tool, consistent results; no per-server wiring |
| Operators | Serverless, alarmed, budget-capped, reproducible deployments |
| Tool owners | Publish a server once; every agent can discover it by describing what it needs |
