# MCP Gateway — Deployment Guide

> Step-by-step: local run → AWS bootstrap → CI/CD → first deploy → connect agents → operate.
> Architecture background: [01-architecture-and-decisions.md](01-architecture-and-decisions.md)

## 0. What you will deploy and what it costs

| Resource | Count | Idle cost / month |
|---|---|---|
| API Gateway HTTP API | 1 | $0 (pay per request: $1.00 / million) |
| Lambda (arm64, container image) | 6 functions | $0 (pay per use; generous free tier) |
| DynamoDB on-demand table | 1 | ≈ $0 (pay per request; storage pennies) |
| S3 bucket | 1 | ≈ $0.01 |
| SQS queues (jobs, 2 DLQs), SNS topics (events, alerts) | 5 | $0 |
| ECS cluster + Fargate task definition (no service) | 1 | $0 (pay only while a long job runs: ≈ $0.02 per vCPU-hour at 0.5 vCPU / 1 GB) |
| EventBridge rules (sweeper every 5 min, sync every 6 h) | 2 | $0 (≈ 8,800 Lambda invocations/month, inside free tier) |
| CloudWatch alarms | 5 | $0–0.50 (first 10 alarms free) |
| CloudWatch Logs (14-day retention) | – | ≈ $0.50 per GB ingested |
| SSM SecureString parameters (standard tier) | 2+ | $0 |
| ECR repository (20 images kept) | 1 | ≈ $0.05–0.15 |
| AWS Budget ($5) | 1 | $0 (first two budgets free) |

Rough usage cost (us-east-1, 1 GB API Lambda, ~150 ms per call, a few DynamoDB operations per call):
≈ $0.000006 per gateway call → ≈ $0.60 per 100,000 calls, ≈ $6 per million, plus logs. Prices change and differ
by region; check the AWS pricing pages before relying on these numbers.

## 1. Prerequisites

* AWS account with permissions to create IAM roles (for the one-time bootstrap) and AWS CLI v2 configured.
* Terraform ≥ 1.10 (S3-native state locking).
* Docker with buildx (for manual deploys; CI builds images for you).
* Python 3.12 for local development.
* A GitHub repository for this code (for CI/CD).
* Region with **Amazon Bedrock Titan Text Embeddings V2** (`amazon.titan-embed-text-v2:0`), e.g. `us-east-1`.

## 2. Run locally first (5 minutes)

```bash
make install                 # .venv with dev extras
cp .env.example .env         # local settings: dev API key, pepper, hashing embedder
make check                   # ruff + tests + retrieval accuracy gate
make dev                     # gateway on http://127.0.0.1:8080/mcp with 3 sample upstreams (47 tools)
```

Try it from another shell:

```bash
curl -s localhost:8080/health
curl -s -H "x-api-key: $(grep MGW_DEV_API_KEY .env | cut -d= -f2)" localhost:8080/v1/savings | head -c 600
.venv/bin/mcp-gateway search "post a message to the deploys channel"
.venv/bin/mcp-gateway bench      # free direct-vs-dynamic comparison → eval/reports/benchmark.html
```

Connect Claude Code to the local gateway:

```bash
claude mcp add --transport http mcp-gateway http://127.0.0.1:8080/mcp --header "x-api-key: <MGW_DEV_API_KEY from .env>"
```

Persistent local state (DynamoDB Local) instead of memory: `make compose`. Full local workflow, tests and
debugging: [05-local-development-and-testing.md](05-local-development-and-testing.md) and
[06-testing-and-debugging.md](06-testing-and-debugging.md).

## 3. Enable Bedrock embeddings (AWS console, once per region)

1. Open **Amazon Bedrock → Model access** in your deployment region.
2. Enable **Titan Text Embeddings V2**. Access is usually granted within minutes.

No Bedrock? Deploy with the hashing embedder instead: in `infra/terraform/envs/<env>/main.tf` add
`extra_env = { MGW_EMBEDDER = "hashing" }` to the module block (lower semantic accuracy, no cost).

## 4. Bootstrap the AWS account (once)

Creates the Terraform state bucket, the ECR repository and the GitHub OIDC deploy role.

```bash
terraform -chdir=infra/terraform/bootstrap init
terraform -chdir=infra/terraform/bootstrap apply -var github_repo=<OWNER>/<REPO>
terraform -chdir=infra/terraform/bootstrap output
```

Note the outputs `state_bucket`, `ecr_repository_url` and `deploy_role_arn`.
If the account already has a GitHub OIDC provider, add `-var create_oidc_provider=false`.

**Check which OIDC subject format your repository uses** before applying. Newer repositories send an
*immutable* subject (`repo:OWNER@OWNER_ID/REPO@REPO_ID`), and a role that expects `repo:OWNER/REPO` then fails
with `Not authorized to perform sts:AssumeRoleWithWebIdentity`:

```bash
gh api repos/<OWNER>/<REPO>/actions/oidc/customization/sub
# "use_immutable_subject": true  → pass the prefix it prints:
terraform -chdir=infra/terraform/bootstrap apply -var github_repo=<OWNER>/<REPO> \
  -var 'github_sub_prefix=<sub_claim_prefix from above>'
```
The bootstrap state stays in `infra/terraform/bootstrap/terraform.tfstate`; keep it safe (it is in `.gitignore`).

## 5. Configure GitHub

Repository **Settings → Secrets and variables → Actions → Variables**:

| Variable | Value |
|---|---|
| `AWS_DEPLOY_ROLE_ARN` | `deploy_role_arn` output |
| `TF_STATE_BUCKET` | `state_bucket` output |
| `AWS_REGION` | e.g. `us-east-1` |
| `ALERT_EMAILS` | JSON list, e.g. `["ops@example.com"]` (budget and alarm emails) |

**Settings → Environments**: create `dev` and `prod`. Add required reviewers to `prod`.
Optional secret `ANTHROPIC_API_KEY` enables the manual real-Claude benchmark workflow (`llm-benchmark`).

> **Keep CI and your laptop in step.** CI does not read `terraform.tfvars`; it passes `ALERT_EMAILS` and
> `AWS_REGION` from these variables. Set `ALERT_EMAILS` to exactly the list in your `terraform.tfvars`: if it is
> missing, CI applies `alert_emails = []` and deletes the email subscriptions.

### When the pipelines run

| Event | `ci` | `deploy` | `llm-benchmark` |
|---|---|---|---|
| Pull request (ready for review) | ✅ lint, tests, eval gate, Terraform validate | — | — |
| Draft pull request | ⏸ runs when marked ready | — | — |
| Push to a feature branch | ✅ | — | — |
| Push to `main`/`master`, code or infra changed | via `deploy` | ✅ tests, then deploy `dev` | — |
| Push to `main`/`master`, only `tests/`, `eval/` or CI files changed | via `deploy` | tests only, deploy skipped | — |
| Only `*.md`, `docs/`, `LICENSE`, `.gitignore` changed | ❌ | ❌ | — |
| `[skip ci]` in the commit message | ❌ | ❌ | — |
| `[skip deploy]` in the commit message | — | tests only, deploy skipped | — |
| Tests or the retrieval gate fail | ❌ failed | deploy skipped | — |
| `AWS_DEPLOY_ROLE_ARN` not set (forks, before setup) | — | tests only, deploy skipped | — |
| Manual run (Actions → Run workflow) | ✅ any branch | ✅ `dev` or `prod` (prod waits for approval) | ✅ only way to run it (costs money) |

"Deployable files" are `src/`, `config/`, `examples/`, `infra/terraform/envs/`, `infra/terraform/modules/`,
`Dockerfile`, `.dockerignore`, `pyproject.toml` and `deploy.yml`. The decision and its reason appear as a notice
on the workflow run ("Deploy decision").

## 6. Configure upstream MCP servers

Edit `config/gateway.aws.yaml` (it is baked into the image). The demo config runs the three sample servers
in-process; replace them with your servers:

```yaml
upstreams:
  - name: github
    transport: http
    url: https://api.githubcopilot.com/mcp/
    headers: {Authorization: "ssm:/mcp-gateway/dev/upstreams/github-token"}
  - name: warehouse
    transport: http
    url: https://mcp.internal.example.com/mcp
    tools:
      export_report: {expected_duration_s: 1200, max_runtime_s: 7200}   # route straight to a job
      run_query: {search_hints: "SQL, look up rows, count records"}      # everyday words; only search sees them
```

Store upstream credentials in SSM under the environment prefix (the Lambda roles can read `/mcp-gateway/<env>/*`):

```bash
aws ssm put-parameter --type SecureString --name /mcp-gateway/dev/upstreams/github-token --value "Bearer ghp_…"
```

`read_only: true` on an upstream registers only the tools that server marks read-only. `config/gateway.aws.yaml` has
these servers:

| Servers | State | Account |
|---|---|---|
| `github`, `atlassian`, `datadog`, `postman`, `gmail`, `drive`, `docs`, `sheets`, `slides`, `calendar` | on | each person's own |
| `awsdocs`, `mslearn`, `context7` (public documentation) | on | none needed; search words go to AWS, Microsoft and Upstash |
| `aws` (live AWS resources) | on | one shared role that can only list and describe (6.3) |
| `jenkins` | off, needs your Jenkins address (6.4) | each person's own |
| `sentry`, `linear` | off, ready to use | each person's own |
| `workspace`, `data` (demo) | off: made-up data, and `data` jobs start paid containers | none |

Drive has been tested with a real account, and Atlassian sign-in has too. Datadog, Postman, Sentry and Linear have not.
A server whose token is missing in SSM shows `ok: false` in the sync report and does not affect the others. Figma accepts
only clients from its own catalog, and Slack needs an app registered in your workspace, so neither is included.

New tools that a vendor adds to a known server, tools with suspicious wording, and tools that suddenly claim to be safer
are held until an admin approves them. Then run a sync:

```bash
mcp-gateway tools list --quarantined
```
```bash
mcp-gateway tools approve "context7.*"
```

### 6.1 Each person's own account (`user_auth`)

With `user_auth` on an upstream, every call uses the caller's own credential. People open `<gateway URL>/connect`, enter
their gateway key, and paste a token or sign in. Until then, calls to that server fail with `connect_required`.

1. Give each person their own key: `mcp-gateway keys create --subject <person> --roles engineer`.
2. Set `enabled: true` for the server and allow `"<name>.*"` for a role.
3. GitHub, Atlassian, Datadog, Postman: store a low-permission service token in the SSM parameter named in `headers`. It is
   used only to list the tools. For Atlassian the value is `Basic <base64 of email:token>`, and an organization admin
   must first turn on **API token** under Atlassian Administration > Connectors > Atlassian MCP server > Authentication.
4. Google: in one Google Cloud project, enable both the MCP services (`gmailmcp`, `drivemcp`, `docsmcp`, `sheetsmcp`,
   `slidesmcp`, `calendarmcp`) and the product APIs (`gmail`, `drive`, `docs`, `sheets`, `slides`, `calendar-json`), all
   under `.googleapis.com`. Set up the consent screen, add the scopes from the config, then create a **Web application**
   OAuth client with "Use this client for an AI-powered agent" ticked and the redirect URI
   `<gateway URL>/oauth/callback`. Store the client id and secret in the two SSM parameters named in the config. While
   an External app is in "Testing", only its listed test users can sign in, and they must reconnect every 7 days.
   If `drive.read_file_content` is quarantined after the sync, read its description and run
   `mcp-gateway tools approve drive.read_file_content`.
5. When someone leaves: revoke their key, then `mcp-gateway connections remove --subject <person>`.

Also set roles, tenants (`webhook_domains` = hosts allowed to receive job webhooks) and `pricing_model`.
stdio-only servers cannot run inside Lambda: run them behind an HTTP wrapper (e.g. a small container) and use
`transport: http`.

### 6.2 Sign in with Cognito instead of a gateway key

Terraform creates a Cognito user pool. Only an administrator can add people. Keys keep working, for scripts.

Add a person (Cognito emails them a temporary password):

```bash
aws cognito-idp admin-create-user --user-pool-id <user_pool_id> --username <email> --user-attributes Name=email,Value=<email> Name=email_verified,Value=true
```

Give them a role. The group name is the role name. Everyone also gets the `default` role, which allows no tools in
`config/gateway.aws.yaml`, so a person without a group sees nothing:

```bash
aws cognito-idp admin-add-user-to-group --user-pool-id <user_pool_id> --username <email> --group-name engineer
```

Each person runs the command in the Terraform output `claude_login_command`, then signs in with `/mcp` in Claude Code.
On `/connect` they choose **Sign in to the gateway**.

When someone leaves, do all three. The gateway checks tokens without calling Cognito, so a login already in use works
for up to 65 more minutes:

```bash
aws cognito-idp admin-disable-user --user-pool-id <user_pool_id> --username <email>
```
```bash
aws cognito-idp admin-user-global-sign-out --user-pool-id <user_pool_id> --username <email>
```
```bash
mcp-gateway connections remove --subject <their "sub" value, from admin-get-user>
```

`login_mfa = "ON"` makes an authenticator-app code compulsory. To use a company login later, add it to the pool as an
identity provider; the gateway does not change, but people get a new identity and connect their accounts again.

### 6.3 Live AWS resources (`aws`)

AWS's own MCP server can call any AWS API, so the gateway signs in to it as the role `<name>-aws-read`. Terraform creates
that role with AWS's `ViewOnlyAccess` policy plus CloudWatch alarms, and blocks stored data: S3 objects, table rows,
secrets, start-up scripts and API key values. It covers only the AWS account the gateway runs in.

### 6.4 Jenkins

1. Install the **MCP Server** plugin in Jenkins. Jenkins must be reachable from AWS over https; the gateway's Lambdas
   are not in your network. If it is not, add Jenkins to each developer's Claude Code instead (last command).
2. Store the address and a low-permission token (used only to list the tools):

```bash
aws ssm put-parameter --type SecureString --name /mcp-gateway/dev/jenkins-url --value "https://<jenkins>/mcp-server/stateless"
```
```bash
aws ssm put-parameter --type SecureString --name /mcp-gateway/dev/jenkins-token --value "Basic <base64 of user:token>"
```

3. Set `enabled: true` for `jenkins`, deploy, then connect your own account on `/connect`. Only tools that the plugin
   marks read-only are registered. If the sync shows 0 tools, the plugin version does not mark them.

Jenkins inside your network, without the gateway:

```bash
claude mcp add -s user --transport http jenkins https://<jenkins>/mcp-server/mcp --header "Authorization: Basic <base64 of user:token>"
```

### 6.5 Browser tests (Playwright)

This runs on each tester's computer, not in the gateway: it needs a real browser and must reach local and staging sites.

```bash
claude mcp add -s user playwright -- npx -y @playwright/mcp@0.0.88 --browser chrome --isolated
```

### 6.6 Data-leak scanning

`security.dlp` in the gateway config. `results: mask` hides matches before the model sees them, and `meta.masked` says
how many. `arguments: block` refuses a call that would send one. Add `email` to `detect` to hide addresses too.

## 7. First deployment

**Option A — CI (recommended):** push to `main` (or `master`). The `deploy` workflow runs the tests, then builds the arm64 image, pushes it to ECR,
runs `terraform apply` for `dev`, invokes the sync Lambda and checks `/health`.

**Option B — from your machine:**

```bash
cp infra/terraform/envs/dev/backend.hcl.example infra/terraform/envs/dev/backend.hcl         # set bucket
cp infra/terraform/envs/dev/terraform.tfvars.example infra/terraform/envs/dev/terraform.tfvars # set emails
make deploy ENV=dev            # build + push + terraform apply + sync + smoke test
terraform -chdir=infra/terraform/envs/dev output
```

Outputs: `mcp_url`, `connect_url`, `user_pool_id`, `claude_login_command`, `health_url`, `savings_url`, `sync_function_name`, `cli_env`.

After the first apply:

1. **Confirm the SNS subscription emails** sent to `ALERT_EMAILS` (otherwise budget/alarm emails are not delivered).
2. Check `curl <health_url>` returns `{"ok":true,…}`.

## 8. Create API keys and review the registry

The CLI talks to DynamoDB/SSM directly with your AWS credentials. Export the `cli_env` output first:

```bash
eval "$(terraform -chdir=infra/terraform/envs/dev output -json cli_env | python3 -c \
  'import json,sys; [print(f"export {k}={v}") for k,v in json.load(sys.stdin).items()]')"

mcp-gateway keys create --tenant default --subject my-agent --roles engineer --ttl-days 90
#   → {"api_key": "mgw_…", …}   shown once; only a hash is stored
mcp-gateway keys list
mcp-gateway tools list --quarantined          # anything flagged at sync
mcp-gateway tools approve <server.tool>       # after reviewing its description/schema
mcp-gateway savings --days 7
```

Admin keys (`--roles admin`) can also call `POST /v1/admin/sync` and read all tenants' savings.

## 9. Connect agents

In AWS, send the key as a bearer token (the API Gateway authorizer reads the `Authorization` header):

```bash
claude mcp add --transport http mcp-gateway https://<api-id>.execute-api.<region>.amazonaws.com/mcp \
  --header "Authorization: Bearer mgw_<id>_<secret>"
```

Python (MCP SDK 2.x):

```python
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}) as http:
    async with Client(streamable_http_client(f"{url}/mcp", http_client=http)) as client:
        res = await client.call_tool("tool_gateway", {"action": "search", "query": "create a ticket"})
```

## 10. Verify long jobs and webhooks

```jsonc
{"action": "execute", "tool": "data.run_backfill", "mode": "async",
 "arguments": {"table": "analytics.orders", "start_date": "2026-01-01", "end_date": "2026-01-31", "duration_s": 60},
 "idempotency_key": "backfill-jan", "callback_url": "https://hooks.example.com/mcp-jobs"}
```

This needs the demo `data` server: set it to `enabled: true` first.

Then `{"action": "job", "job_id": "<id>"}` until `SUCCEEDED`, and `{"action": "job", "job_id": "<id>", "op": "result"}`.

Webhook receivers verify the signature (secret: `aws ssm get-parameter --with-decryption --name /mcp-gateway/<env>/webhook-secrets/<tenant>`):

```python
import hashlib, hmac, time

def verify(secret: str, body: bytes, header: str, tolerance_s: int = 300) -> bool:
    parts = dict(p.split("=", 1) for p in header.split(","))
    ts, sig = int(parts["t"]), parts["v1"]
    if abs(time.time() - ts) > tolerance_s:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)
```

Jobs that used a person's own account send no summary and no `result_url`.

Payload: `{event, job_id, tenant, tool, status, summary, duration_s, error?, ts, result_url?}` where `result_url`
is a presigned S3 link valid for 15 minutes. Deliveries can repeat (at-least-once): de-duplicate on the
`X-MGW-Delivery-Id` header (`<job_id>:<event>`, identical on every retry).

## 11. Promote to prod

Run the `deploy` workflow manually with `environment: prod` (approval required if configured). The prod stack
has point-in-time recovery and deletion protection on the table and does **not** create a second budget
(budgets are account-wide; the dev stack owns the $5 budget). If prod lives in its own account, set
`create_budget = true` there.

## 12. Operations

| Task | How |
|---|---|
| Change upstreams/roles/tenants | Edit `config/gateway.aws.yaml`, merge → CI deploys and re-syncs. |
| Force a registry sync | `aws lambda invoke --function-name mcp-gateway-<env>-sync out.json`, or `POST /v1/admin/sync`. |
| Revoke a key | `mcp-gateway keys revoke <key_id>`. Effective within 5 min (authorizer cache) + 60 s (in-app cache). |
| Rotate the pepper | Not routine: invalidates every key. Put a new value in `/mcp-gateway/<env>/api-key-pepper`, re-issue keys. |
| Rotate a webhook secret | Update `/mcp-gateway/<env>/webhook-secrets/<tenant>`; receivers accept old+new during the switch. |
| Kill switch (stop all traffic) | Set `api_reserved_concurrency = 0` in the env module block and apply (or in the console: Lambda → Concurrency → 0). |
| Logs | CloudWatch log groups `/aws/lambda/mcp-gateway-<env>-*` and `/ecs/mcp-gateway-<env>-job` (JSON, secrets redacted). |
| Metrics | CloudWatch EMF namespace `MCPGateway` (`Calls`, `SavedTokens`, `Errors`, dimension `Env`); Lambda/API Gateway built-in metrics for latency; `/v1/savings`. |
| Jobs stuck in DLQ | Inspect `mcp-gateway-<env>-jobs-dlq`; redrive from the SQS console after fixing the cause. |
| Failed webhooks | `mcp-gateway-<env>-webhook-dlq` holds the events; the job result is still available via `job op=result`. |
| Roll back | Re-run `deploy` for the previous commit (images are immutable and tagged by SHA). |
| Tear down | `terraform -chdir=infra/terraform/envs/<env> destroy -var image_tag=x` (prod: disable deletion protection first). |

## 13. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `401` from API Gateway with a valid key | Key sent as `x-api-key`: in AWS use `Authorization: Bearer mgw_…`. |
| `403 Forbidden` on `/v1/admin/*` | Key lacks a role with `admin: true`. |
| Search returns nothing | Registry not synced yet (invoke the sync Lambda) or the caller's role allows no tools. |
| Sync report shows an upstream error | Check URL/headers; SSM parameter path under `/mcp-gateway/<env>/`; the upstream's own logs. Other servers keep working. |
| `AccessDeniedException` from Bedrock | Titan V2 model access not enabled in this region (step 3). |
| Lambda image update fails with manifest error | Build with `--provenance=false` (the Makefile and CI do). |
| `timeout_retry_async` errors | Tool slower than 25 s: call again with `mode: "async"`; add `expected_duration_s` to its config. |
| Job stays `QUEUED` | Worker Lambda errors (check logs) or SQS mapping disabled; sweeper marks it `INTERRUPTED` after 15 min. |
| Fargate job never starts | Default VPC missing or no default subnets; task role/execution role permissions; ECR pull from public subnet needs `assignPublicIp` (set). |
| Budget email not received | SNS email subscription not confirmed; AWS billing data lags 8–24 h. |
