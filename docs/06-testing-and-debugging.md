# MCP Gateway — Testing and Debugging

> Everything you do **after** the local setup works: exercising each flow by hand, the automated test suite,
> search-quality and savings measurement, testing the Lambda image, and debugging.
> Set up first: [05-local-development-and-testing.md](05-local-development-and-testing.md).

## 1. Exercising the main flows by hand

Use `examples/try_gateway.py` as a starting point, or any MCP client. Each line is one `tool_gateway` call.

| Flow | Call(s) | What to look for |
|---|---|---|
| Search | `{"action":"search","query":"which PRs need review"}` | `devtools.list_pull_requests` near the top; scores 0..1 |
| Multi-intent | `{"action":"search","query":"find the failing CI build and then notify the team on slack","top_k":4}` | tools for both steps, exactly 4 results |
| Describe | `{"action":"describe","tools":["data.run_sql_query"]}` | compact schema + hints |
| Validation | `{"action":"execute","tool":"data.run_sql_query","arguments":{"limit":"many"}}` | `invalid_arguments` with a hint; upstream not called |
| Trimming | `{"action":"execute","tool":"data.run_sql_query","arguments":{"sql":"select *","limit":2000}}` | `meta.truncated: true`, `original_tokens` ≈ 7,300 → `tokens` ≤ 2,000 |
| Destructive | `{"action":"execute","tool":"devtools.merge_pull_request","arguments":{"repo":"a/b","number":1}}` | `confirmation_required`; repeat with `"confirm": true` |
| Permissions | call `devtools.delete_branch` with a key whose roles include `default` | `forbidden` (`default` denies `*.delete_*`; deny wins over `admin`) |
| Long job | `{"action":"execute","tool":"data.run_backfill","arguments":{"table":"t","start_date":"2026-01-01","end_date":"2026-01-31","duration_s":5},"idempotency_key":"k1"}` | `QUEUED`, `eta_s`, `poll_after_s`; same key again returns the same `job_id` |
| Job status / result | `{"action":"job","job_id":"j_…"}`, then `"op":"result"` | `RUNNING` → `SUCCEEDED` with a summary; trimmed result |
| Cancel | start a job with `"duration_s":60`, then `{"action":"job","job_id":"j_…","op":"cancel"}` | `CANCELLED`; the call stops within a heartbeat |
| Sync timeout | set `MGW_SYNC_TIMEOUT_S=2`, run `devtools.run_workflow` with `"mode":"sync","arguments":{"repo":"a/b","workflow":"ci.yml","duration_s":5}` | `timeout_retry_async`: the tool is not read-only, so it is never re-run silently (a read-only tool would be re-run as a job automatically) |
| Savings | `GET /v1/savings?days=1` | direct vs dynamic tokens, USD, selection accuracy, catalog size |

### 1.1 Testing webhooks locally

The local config sets `allow_http_webhooks: true`, so callbacks may target `http://127.0.0.1`. (This switch
disables the https, allowlist and private-IP checks. It must stay `false` in deployed configs.)

Start a receiver that verifies signatures:

```python
# save as /tmp/hook.py and run: .venv/bin/python /tmp/hook.py
import http.server, json, os
from mcp_gateway.jobs.webhook import verify

SECRET = os.environ.get("MGW_WEBHOOK_SECRET", "dev-webhook-secret-change-me")

class Hook(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["content-length"]))
        ok = verify(SECRET, body, self.headers.get("X-MGW-Signature", ""))
        print("signature ok:", ok, json.dumps(json.loads(body), indent=1))
        self.send_response(204 if ok else 401)
        self.end_headers()

http.server.HTTPServer(("127.0.0.1", 9099), Hook).serve_forever()
```

Then submit a job with `"callback_url": "http://127.0.0.1:9099/hook"`. When the job finishes, the receiver
prints the event (`job.succeeded`, `job.failed`, `job.cancelled`, …) and `signature ok: True`. Use the same
`MGW_WEBHOOK_SECRET` for the gateway and the receiver.

## 2. Automated tests

```bash
make test                                       # all tests, ~8 s, no network, no AWS
.venv/bin/pytest -q tests/test_gateway.py       # one file
.venv/bin/pytest -q -k "long_running or cancel" # by name
.venv/bin/pytest -q -x --lf                     # stop at first failure, rerun last failures
.venv/bin/pytest -q -s -k search                # show print output
```

### 2.1 What each file covers

| File | Scope |
|---|---|
| `tests/test_search.py` | Hybrid ranking, permission filtering before ranking, index serialization and embedding reuse, query splitting, schema compaction. |
| `tests/test_security.py` | API key lifecycle and expiry, policy (deny wins, tenant scope), rate limits, tool-poisoning quarantine, schema-drift quarantine and approval, webhook signatures, callback URL/SSRF checks, log redaction. |
| `tests/test_gateway.py` | Full gateway over the in-process sample servers: search → describe → execute, validation, permissions, destructive confirmation, long jobs and idempotency, cancel, sync timeout → learned async, sweeper, Fargate routing (fake launcher, SQS redelivery), normalizer and trimming, multi-intent `top_k`. |
| `tests/test_sandbox.py` | Code sandbox: useful scripts, about 55 blocked constructs, resource attacks with time and memory limits. |
| `tests/test_code_action.py` | `action=code` through the gateway: savings, parallel calls, read-only rule, roles, quarantine, rate limit, timeout; search hints. |
| `tests/test_dlp.py` | Data-leak scanning: what is masked, what stays, speed on hostile text, `execute`, `code`, jobs and arguments. |
| `tests/test_aws_upstream.py` | Signed AWS requests, one session per person, which tools become read-only, hidden server addresses. |
| `tests/test_connections.py` | Personal connections with two people, a fake server and a fake OAuth provider (`tests/fake_company.py`): separation, encryption, refresh, private jobs, sign-in attacks. |
| `tests/test_login.py` | Sign-in through a fake Cognito (`tests/fake_login.py`) with a real MCP client; forged, expired and foreign tokens. |
| `tests/test_http.py` | Real MCP client over Streamable HTTP against a uvicorn server: one tool exposed, API keys, 401/403, savings endpoint; Lambda handler over repeated API Gateway events. |
| `tests/test_aws.py` | DynamoDB/S3/SQS/SNS adapters against moto; worker partial-batch failures; authorizer handler. |
| `tests/test_eval.py` | Stemmer, action intent, retrieval scoring, prompt-cache cost math, simulated benchmark, real-Claude benchmark loop with a scripted fake client. |

### 2.2 Fixtures (`tests/conftest.py`)

| Fixture | Gives you |
|---|---|
| `settings` | Local settings tuned for tests (short heartbeats, 5 s sync timeout, quiet logs). |
| `container` | A fully wired gateway with an in-memory store, a temporary blob dir, and the three sample servers already synced. Async fixture. |
| `engineer` | A principal with role `engineer` (all sample tools, destructive allowed). |
| `viewer` | A principal with role `default` (denies `*.delete_*`, no destructive). |

`make_settings(**overrides)` builds custom settings. Async tests need no decorator (`asyncio_mode = auto`).

### 2.3 Writing a test

```python
async def test_invoice_search(container, engineer):
    out, is_error = await container.gateway.handle(engineer, {"action": "search", "query": "get an invoice"})
    assert not is_error
    assert out["results"][0]["tool"] == "billing.get_invoice"
```

Guidelines:

* Go through `container.gateway.handle(principal, request)`. It is exactly what the MCP tool calls, including
  rate limiting, metering and audit.
* To test a new upstream, add it as an `inprocess` server in `config/gateway.yaml` (the fixture loads that file),
  or build a `GatewayConfig` in the test and pass it to `build_container`.
* AWS code: wrap it in moto's `mock_aws()` (see the `aws_env` fixture in `tests/test_aws.py`). Never call real AWS
  from tests.
* Time-based behavior (heartbeats, sweeper): create the `Job` with old timestamps rather than sleeping
  (see `test_sweeper_interrupts_stale_job`).
* Long jobs: use small `duration_s` values and the `wait_job` helper in `tests/test_gateway.py`.

## 3. Measuring search quality and savings

```bash
make eval            # retrieval accuracy; fails below recall@3 0.90 (same gate as CI)
make bench           # simulated direct vs dynamic comparison (free)
```

Reports go to `eval/reports/`: `retrieval.json` (metrics and every miss), `benchmark.json` and
`benchmark.html` (open in a browser).

* **Improve search:** add labelled queries to `eval/datasets/queries.jsonl`
  (`{"query": "...", "expected": ["server.tool"]}`), run `make eval`, look at `misses`, then change tool
  descriptions, `search_hints` in the gateway config, or the ranker (`search/index.py` weights, `search/intent.py`, synonyms in `search/embeddings.py`).
  Keep some queries you never tune on, so the numbers stay honest.
* **Add benchmark tasks:** `eval/datasets/tasks.jsonl` lists, per task, the steps (`query`, `tool`, `arguments`).
* **Real Claude runs (costs money):** sign in with `ant auth login` (or set `ANTHROPIC_API_KEY`), then

  ```bash
  .venv/bin/mcp-gateway bench --mode llm --limit 2          # 2 tasks × 3 modes, claude-opus-5-5
  .venv/bin/mcp-gateway bench --mode llm --provider bedrock # through Amazon Bedrock with your AWS credentials
  ```

  It runs each task with every tool exposed, with prompt caching, and through the gateway, and reports billed
  tokens, cost, tool calls and whether the expected tools were run. Start with `--limit 1` to see the cost.

## 4. Testing the Lambda image locally

The image contains AWS's Lambda Runtime Interface Emulator, so the real handler can be invoked without AWS:

```bash
docker build -t mcp-gateway:dev .
docker run --rm -p 127.0.0.1:9000:8080 -e MGW_BACKEND=local -e MGW_AUTH_MODE=disabled \
  -e MGW_EMBEDDER=hashing mcp-gateway:dev
```

```bash
curl -s localhost:9000/2015-03-31/functions/function/invocations -d '{
  "version":"2.0","routeKey":"$default","rawPath":"/health","rawQueryString":"",
  "headers":{"host":"local"},
  "requestContext":{"http":{"method":"GET","path":"/health","sourceIp":"127.0.0.1","protocol":"HTTP/1.1"},
                    "stage":"$default","requestId":"r1","domainName":"local"},
  "body":null,"isBase64Encoded":false}'
```

Send `POST /mcp` events the same way (JSON-RPC in `body`, headers `content-type: application/json` and
`accept: application/json, text/event-stream`). Check the Fargate entry point inside the image with
`docker run --rm --entrypoint python mcp-gateway:dev -c "import mcp_gateway.entrypoints.fargate_job"`.

The image is built for your machine's architecture here; deployments build `linux/arm64` (`make build`).

## 5. Debugging

| Need | How |
|---|---|
| More logs | `MGW_LOG_LEVEL=DEBUG make dev`. Logs are JSON lines; secrets are redacted. |
| Follow one call | Audit lines carry `action`, `subject`, `tenant`, `tool`, `outcome` and argument **keys** (never values). |
| Why a tool ranks low | `mcp-gateway search "<query>"`, compare scores; check its description and name; add the query to the eval set. |
| A tool is missing from search | `mcp-gateway tools list` → is it `quarantined`? (`tools approve <id>`), disabled, or denied for your role? |
| Upstream errors | The sync report (`POST /v1/admin/sync`) shows per-server `ok`/error; run the server standalone ([setup guide, step 12](05-local-development-and-testing.md#step-12-optional-add-your-own-mcp-server)) to isolate it. |
| A job is stuck | `mcp-gateway jobs show <id>` (needs DynamoDB Local to share state with the server, setup step 10); `mcp-gateway jobs sweep`. |
| Start clean | Restart the server (in-memory state is gone); delete `.data/` for local blobs; `docker compose down -v` for DynamoDB Local. |
| Debugger | Run `.venv/bin/python -m mcp_gateway.cli serve` under your IDE's debugger, or debug a single test with `pytest -k name`. |

## 6. Before opening a pull request

```bash
make check                                  # ruff + tests + retrieval gate (what CI runs)
make bench                                  # if you touched search, trimming or metering: compare reports
terraform fmt -recursive infra/terraform    # if you touched Terraform (CI checks fmt and validate)
```

* Update `config/gateway.aws.yaml` too if a change needs new settings in AWS.
* Add or update tests with every behavior change; new upstream behaviors get an in-process sample tool.
* Update `docs/` when flows, limits or commands change.
