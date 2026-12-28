# MCP Gateway — Local Setup

This guide has two sections:

1. **[How local differs from production](#section-1--how-local-differs-from-production)**: what runs differently on
   your machine than in AWS, and what that means when you test.
2. **[Local setup, step by step](#section-2--local-setup-step-by-step)**: every step from a clean machine to an
   agent using the gateway, with the output you should see at each step.

No AWS account is needed. After setup, continue with [06-testing-and-debugging.md](06-testing-and-debugging.md).

---

## Section 1 — How local differs from production

The application code is the same in both places. Two settings choose the adapters: `MGW_BACKEND` (`local` or `aws`)
and the config file (`config/gateway.yaml` or `config/gateway.aws.yaml`).

### 1.1 Component by component

| Component | Local (your machine) | Production (AWS) |
|---|---|---|
| Entry point | `mcp-gateway serve` (uvicorn) on `http://127.0.0.1:8080` | API Gateway HTTP API → Lambda |
| Request time limit | None | 30 s per request (API Gateway) |
| Authentication | Checked inside the app | Lambda authorizer, before the app runs |
| API key header | `x-api-key: <key>` **or** `Authorization: Bearer <key>` | `Authorization: Bearer <key>` **only** |
| First API key | `MGW_DEV_API_KEY` from `.env`, registered as **admin** at startup | None. Create keys with `mcp-gateway keys create` |
| Registry, keys, jobs, usage, cache | In memory: **lost when the server stops** (or DynamoDB Local, step 10) | DynamoDB |
| Search index and job results | Files under `.data/` | S3 |
| Embeddings | `hashing`: offline, free, matches words | Bedrock Titan v2: matches meaning |
| Vector store | In memory (or Qdrant, step 11) | In memory inside Lambda, loaded from S3 |
| Long-running jobs | Background thread in the same process, any length | SQS → worker Lambda (≤ 10 min) or Fargate (longer) |
| Job events and webhooks | Sent directly by the process | SNS → notifier Lambda, 2 retries, then a dead-letter queue |
| Webhook URLs | `http://` and any host allowed (`allow_http_webhooks: true`) | `https://` only, tenant allowlist, public IPs only |
| Secrets | `.env` and environment variables | SSM Parameter Store (SecureString) |
| Upstream transports | `inprocess`, `http`, `sse`, `stdio` | `inprocess`, `http`, `sse` (no `stdio` in Lambda) |
| Upstream servers | The three sample servers, in process | The same samples until you replace them in `config/gateway.aws.yaml` |
| Job sweeper and registry sync | Not scheduled: run `mcp-gateway jobs sweep` or `POST /v1/admin/sync` | EventBridge schedules (sweeper every 5 min) |
| Logs and metrics | JSON lines in your terminal | CloudWatch Logs and metrics, alarms, $5 budget alarm |
| Cost | Free | Pay per use (see [02-deployment-guide.md](02-deployment-guide.md)) |

### 1.2 What this means when you test locally

* **Search results differ from production.** The local `hashing` embedder matches words, not meaning. A query that
  works in AWS (Bedrock) may rank differently locally, and the reverse. To test with real embeddings locally, set
  `MGW_EMBEDDER=bedrock` (needs AWS credentials and Bedrock model access).
* **Timeouts do not show up locally.** Nothing stops a request at 30 s, so a slow call that would fail in AWS can
  succeed locally. The gateway's own sync limit (`MGW_SYNC_TIMEOUT_S`, default 25 s) still applies; lower it to
  test timeout handling.
* **Long jobs never reach Fargate locally.** Job states, polling, cancel and webhooks behave the same, but the
  Lambda-or-Fargate choice and SQS redelivery only run in AWS (and in the moto-based tests).
* **State disappears on restart** with the default in-memory store: keys you created, jobs and savings history.
* **The CLI does not see the server's state** with the in-memory store. Each `mcp-gateway` command is a separate
  process with its own memory. Use DynamoDB Local (step 10) if the CLI must see the server's keys and jobs.
* **Auth is looser locally.** The dev key is an admin key, and `x-api-key` is accepted. A client that works
  locally must send `Authorization: Bearer` in AWS.
* **Webhook checks are off locally.** `allow_http_webhooks: true` disables the https, allowlist and private-IP
  checks. Never copy it into `config/gateway.aws.yaml`.

---

## Section 2 — Local setup, step by step

Run every command from the project folder. Steps 1–9 are required; steps 10–12 are optional.

### Step 1: Check the prerequisites

```bash
python3.12 --version
make --version | head -1
```

You need Python **3.12** and GNU Make. Docker is needed only for steps 10 and 11. Claude Code (or another MCP
client) is needed only for step 8.

| If | Do |
|---|---|
| `python3.12: command not found` | Ubuntu/Debian: `sudo apt install python3.12 python3.12-venv`; macOS: `brew install python@3.12` |
| `make: command not found` | Ubuntu/Debian: `sudo apt install make`; macOS: `xcode-select --install` |

### Step 2: Open the project folder

```bash
cd "/path/to/MCP Server"
ls
```

You should see `src/`, `config/`, `examples/`, `tests/`, `Makefile` and `.env.example`.

### Step 3: Install

```bash
make install
```

This creates `.venv/` and installs the gateway with its development tools. It takes one to two minutes. The last
line starts with `Successfully installed` and includes `mcp-gateway-0.1.0`.

Check:

```bash
.venv/bin/mcp-gateway --help
```

### Step 4: Create your `.env`

```bash
cp .env.example .env
```

Replace the three example secrets with your own values. Generate them with:

```bash
.venv/bin/python -c "import secrets; print('MGW_API_KEY_PEPPER=' + secrets.token_urlsafe(24))"
.venv/bin/python -c "import secrets; print('MGW_DEV_API_KEY=mgw_dev01_' + secrets.token_urlsafe(24))"
.venv/bin/python -c "import secrets; print('MGW_WEBHOOK_SECRET=' + secrets.token_urlsafe(24))"
```

Paste each printed line over the matching line in `.env`. The variables:

| Variable | Value | Required |
|---|---|---|
| `MGW_BACKEND` | `local` | Yes |
| `MGW_CONFIG_PATH` | `config/gateway.yaml` | Yes |
| `MGW_AUTH_MODE` | `api_key` (`disabled` turns auth off; every caller becomes admin) | Yes |
| `MGW_API_KEY_PEPPER` | 16 or more random characters. Changing it invalidates every key. | Yes |
| `MGW_DEV_API_KEY` | `mgw_dev01_` followed by 16 or more characters. This is your admin key. | Yes |
| `MGW_WEBHOOK_SECRET` | Any string; signs webhooks | Yes |
| `MGW_EMBEDDER` | `hashing` (free, offline); `bedrock` needs AWS access | Yes |
| `MGW_TOKEN_COUNTER` | `estimate`; `anthropic` counts exactly and needs Anthropic credentials | Yes |
| `MGW_LOG_LEVEL` | `INFO` (default), `DEBUG` or `WARNING` | No |
| `MGW_DYNAMODB_ENDPOINT` | `http://localhost:8000`, only for step 10 | No |

Values already exported in your shell take precedence over `.env`. `.env` is in `.gitignore`; never commit it.

### Step 5: Run the checks

```bash
make check
```

This runs the linter, the test suite and the search-accuracy gate, in about 15 seconds. It must finish without an
error. Look for these lines:

```text
All checks passed!
222 passed in 24.10s
  top1       0.780
  recall@3   0.940
```

The `miss:` lines in the eval output are expected: they list queries whose expected tool was not ranked first. The
gate fails only if `recall@3` drops below 0.90.

### Step 6: Start the gateway

First check that port 8080 is free:

```bash
curl -s -o /dev/null -w "%{http_code}\n" localhost:8080/health
```

`000` means the port is free. Any other number means another program (for example Jenkins, which also defaults
to 8080) is using it. In that case pick a free port, such as 8090, and use it everywhere below:
`make dev PORT=8090`, `localhost:8090` in steps 7 and 8, and `PORT=8090 .venv/bin/python examples/try_gateway.py`
in step 9.

```bash
make dev                # or: make dev PORT=8090
```

Leave it running in this terminal. Within a few seconds you should see (shortened):

```text
{"level":"INFO", ..., "msg":"dev API key registered (admin)"}
{"level":"INFO", ..., "msg":"registry synced","tools":47,"embedded":0,"quarantined":0,"failed":[]}
{"level":"INFO", ..., "msg":"startup sync","tools":47,"servers":{"devtools":{"ok":true,"tools":18,...},
 "workspace":{"ok":true,"tools":19,...},"data":{"ok":true,"tools":10,...}}}
```

`"tools":47` and `"failed":[]` mean all three sample servers connected. The gateway now serves MCP at
`http://127.0.0.1:8080/mcp`.

### Step 7: Verify the server

Open a second terminal in the project folder:

```bash
KEY=$(grep ^MGW_DEV_API_KEY .env | cut -d= -f2)
curl -s localhost:8080/health; echo
curl -s -o /dev/null -w "%{http_code}\n" -X POST localhost:8080/mcp -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
curl -s -H "x-api-key: $KEY" "localhost:8080/v1/savings?days=1" | head -c 120; echo
```

| Command | Expected |
|---|---|
| `/health` | `{"ok":true,"version":"0.1.0"}` |
| `/mcp` without a key | `401` |
| `/v1/savings` with your key | `{"tenant":"*","days":1,"pricing_model":"claude-opus-5-5","calls":0,...` |

### Step 8: Connect Claude Code

In the same second terminal (it still has `$KEY`):

```bash
claude mcp add --transport http mcp-gateway http://127.0.0.1:8080/mcp --header "x-api-key: $KEY"
claude mcp list
```

`claude mcp list` should show `mcp-gateway` as connected. Start Claude Code and ask, for example:

> Find the failing CI runs in acme/payments-api and post a summary to #deploys.

Claude sees a single tool, `tool_gateway`. It should call it with `action: "search"`, then `execute`.

To remove it later: `claude mcp remove mcp-gateway`.

### Step 9: Run the smoke test

`examples/try_gateway.py` connects with the MCP SDK, then searches, describes, executes, and runs a long job to
completion. It reads the key from `.env`.

```bash
.venv/bin/python examples/try_gateway.py
```

Expected output (the job id differs):

```text
tools exposed:  ['tool_gateway']
search:         ['devtools.list_workflow_runs', 'data.list_dashboards', 'devtools.get_workflow_run']
describe:       ['repo', 'workflow', 'status', 'limit']
execute:        ok = True | result tokens = 179
long job:       submitted j_be7331beb3354135b390 QUEUED
                finished SUCCEEDED
```

Run the `/v1/savings` command from step 7 again: `calls` is now above 0, and `tokens.saved` shows the tokens saved
compared with exposing all 47 tools directly.

**The local setup is complete.** Steps 10–12 are optional.

### Step 10 (optional): Keep state between restarts with DynamoDB Local

Use this when keys, jobs and savings must survive a restart, or when the CLI must see the server's state.

1. Stop the gateway (`Ctrl+C` in its terminal).
2. Start DynamoDB Local. The first run downloads the `amazon/dynamodb-local` image.

   ```bash
   docker compose up -d dynamodb
   ```

3. Add these lines to `.env`:

   ```bash
   MGW_DYNAMODB_ENDPOINT=http://localhost:8000
   AWS_ACCESS_KEY_ID=local
   AWS_SECRET_ACCESS_KEY=local
   AWS_REGION=us-east-1
   ```

4. Start the gateway again with `make dev`. It creates the table on first start.
5. Check that the CLI now sees the server's state:

   ```bash
   .venv/bin/mcp-gateway jobs list
   ```

To wipe the data: `docker compose down -v`. To go back to in-memory state, remove `MGW_DYNAMODB_ENDPOINT` from
`.env` and restart.

Alternative: `make compose` runs both the gateway and DynamoDB Local in Docker, with the gateway on port 8080.

### Step 11 (optional): Use Qdrant as the vector store

```bash
docker compose --profile qdrant up -d qdrant
.venv/bin/pip install -e '.[qdrant]'
```

Add to `.env`, then restart `make dev`:

```bash
MGW_VECTOR_STORE=qdrant
MGW_QDRANT_URL=http://localhost:6333
```

If Qdrant cannot be reached, the gateway logs a warning and uses the in-memory index.

### Step 12 (optional): Add your own MCP server

1. Run your server, or one of the samples, on its own. For example, over HTTP:

   ```bash
   .venv/bin/python -m examples.mcp_servers.devtools --http 9001
   ```

2. Add it under `upstreams:` in `config/gateway.yaml`:

   ```yaml
   upstreams:
     - name: my-server                   # starts with a-z; then a-z, 0-9, - or _; up to 40 characters
       transport: http                   # http | sse | stdio | inprocess
       url: http://127.0.0.1:9001/mcp
       headers: {Authorization: "env:MY_SERVER_TOKEN"}   # optional; value read from .env or the environment
   ```

   For a stdio server, use `transport: stdio` with `command:` and `args:` instead of `url:`.

3. Restart `make dev`, or reload without a restart:

   ```bash
   curl -s -X POST -H "x-api-key: $KEY" localhost:8080/v1/admin/sync
   ```

   The response lists each server with `"ok": true` and its tool count. Its tools are now searchable as
   `my-server.<tool_name>`.

### Stop and reset

| To | Do |
|---|---|
| Stop the gateway | `Ctrl+C` in the `make dev` terminal |
| Clear in-memory state | Restart the gateway |
| Clear the local search index and job results | `rm -rf .data/` |
| Stop DynamoDB Local and Qdrant and delete their data | `docker compose --profile qdrant down -v` |
| Reinstall from scratch | `rm -rf .venv && make install` |

### If a step fails

| Symptom | Cause and fix |
|---|---|
| `API key pepper must be at least 16 characters` | `MGW_API_KEY_PEPPER` is missing from `.env` or too short (step 4). |
| `401` with your key | The key you send differs from `MGW_DEV_API_KEY` in `.env`; or the server started before you edited `.env` (restart it); or `MGW_API_KEY_PEPPER` changed after the key was registered. |
| `address already in use` on `make dev` | Port 8080 is taken. Run `make dev PORT=8090` and use port 8090 in steps 7–9. |
| Step 7: `/health` prints nothing or HTML, `/mcp` returns `403` or `302`, `/v1/savings` returns an HTML page | Another program answers on port 8080 (for example Jenkins), and the gateway is not running there. Check with `curl -sI localhost:8080/ \| grep -i server`. Use another port (step 6). |
| `try_gateway.py` prints `No MCP gateway at ...` or a long `ExceptionGroup` / `MCPError` traceback | Same cause: the URL does not reach the gateway. Start it (step 6) and pass the same port: `PORT=8090 .venv/bin/python examples/try_gateway.py`. |
| `tools` is below 47, or `failed` is not empty | Read the `startup sync` log line: each server shows `ok` or an error. Run that server on its own (step 12) to see its error. |
| `ModuleNotFoundError: examples` | Run commands from the project folder. |
| `claude mcp list` shows the server as failed | The gateway is not running, or the key in `--header` is wrong. Repeat step 7. |
| `make check` fails only in the eval step | Search accuracy dropped below the gate, usually after changing tool descriptions or the ranker. See [06-testing-and-debugging.md](06-testing-and-debugging.md), section 3. |
