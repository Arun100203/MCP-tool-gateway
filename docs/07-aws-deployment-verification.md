# 07 — AWS deployment verification (dev)

What was deployed to AWS, how it was tested, what broke on the way and how each problem was fixed and proven.
Every result below was observed on the live `dev` environment on **2026-12-20**; nothing here is estimated.

| | |
|---|---|
| Environment | `dev`, region `us-east-1` |
| Endpoint | `https://q5k50d7w2g.execute-api.us-east-1.amazonaws.com/mcp` |
| Image | `mcp-gateway:709a6f8-nosub-20261220154557` (linux/arm64) |
| Upstreams | The three demo in-process servers (`devtools`, `workspace`, `data`, 47 tools). No real MCP server yet. |
| Client | Claude Code, entry `mcp-gateway-aws`, `Authorization: Bearer mgw_…` |

---

## 1. Result

| Check | Result | Evidence |
|---|---|---|
| Infrastructure created | ✅ | Bootstrap 11 resources, dev 84 resources (§2) |
| Health endpoint | ✅ | `{"ok":true,"version":"0.1.0"}`, HTTP 200 |
| Auth: no key / wrong key / real key | ✅ | 401 / 403 / 200 (§3.2) |
| MCP `initialize` | ✅ | HTTP 200, protocol `2025-06-18`, `serverInfo mcp-gateway 0.1.0` |
| Claude Code connects | ✅ | `mcp-gateway-aws … ✔ Connected` (3 of 3 checks) |
| Only one tool exposed | ✅ | `tools exposed: ['tool_gateway']` |
| Semantic search | ✅ | Top result `devtools.list_workflow_runs` for "list failing CI workflow runs" |
| Describe (schema on demand) | ✅ | `['repo', 'workflow', 'status', 'limit']` |
| Execute through the gateway | ✅ | `ok = True`, 180 result tokens |
| Long job on Fargate | ✅ | Job `SUCCEEDED`, ECS task exit code 0 (§3.5) |
| Registry sync Lambda | ✅ | 47 tools, 0 quarantined, 0 failed |
| No Lambda timeouts | ✅ | 0 timeouts in the API Lambda after the final deploy |
| Unit tests and eval | ✅ | 69 passed, ruff clean, recall@3 0.94 |
| Webhook delivery on AWS | ⏳ not tested | See §6 |

---

## 2. What was deployed

### 2.1 Bootstrap (once per account) — 11 resources

`terraform -chdir=infra/terraform/bootstrap apply` → `Plan: 11 to add, 0 to change, 0 to destroy`.

| Area | Resources |
|---|---|
| Terraform state bucket | S3 bucket, versioning, encryption, public-access block, lifecycle (5) |
| Image registry | ECR repository, ECR lifecycle policy (2) |
| GitHub Actions access | OIDC provider, deploy role, PowerUser attachment, IAM policy (4) |

### 2.2 Dev environment — 84 resources

`make deploy ENV=dev` → `Plan: 84 to add, 0 to change, 0 to destroy`. `terraform state list` now holds exactly 84
resources (plus one data source).

| Area | Count |
|---|---|
| Lambda functions and their log groups | 12 |
| IAM roles, attachments and policies | 22 |
| API Gateway (API, integration, authorizer, 5 routes, stage, 2 invoke permissions) | 11 |
| DynamoDB, S3 results bucket (6 parts), pepper and webhook secrets in SSM | 11 |
| Jobs: SQS + DLQ, SNS, notifier, 2 schedules, ECS cluster, task definition, security group | 18 |
| Monitoring: alerts topic, 2 email subscriptions, $5 budget, 5 alarms | 10 |
| **Total** | **84** |

### 2.3 Lambda functions (live configuration)

| Function | Memory | Timeout | Arch | State |
|---|---|---|---|---|
| `mcp-gateway-dev-api` | 1024 MB | 29 s | arm64 | Active |
| `mcp-gateway-dev-authorizer` | 512 MB | 10 s | arm64 | Active |
| `mcp-gateway-dev-worker` | 1024 MB | 900 s | arm64 | Active |
| `mcp-gateway-dev-notifier` | 256 MB | 30 s | arm64 | Active |
| `mcp-gateway-dev-sweeper` | 256 MB | 120 s | arm64 | Active |
| `mcp-gateway-dev-sync` | 1024 MB | 300 s | arm64 | Active |

All six run the same image, `mcp-gateway:709a6f8-nosub-20261220154557`.

---

## 3. Evidence

### 3.1 Health

```
$ curl https://q5k50d7w2g.execute-api.us-east-1.amazonaws.com/health
{"ok":true,"version":"0.1.0"}      HTTP 200 in ~1.0 s
```

### 3.2 Authentication

| Request | Result |
|---|---|
| `POST /mcp` with no `Authorization` header | **401** (rejected by API Gateway, the authorizer is not called) |
| `POST /mcp` with `Bearer mgw_fake_xxxxxxxxxxxx` | **403** in 0.97 s (authorizer denied: "invalid API key") |
| `POST /mcp` with the real key | **200**, authorizer context `subject my-agent, tenant default, roles engineer` |

### 3.3 MCP initialize

```json
{"jsonrpc":"2.0","id":1,"result":{
  "capabilities":{"prompts":{"listChanged":false},"resources":{"listChanged":false,"subscribe":false},
                  "tools":{"listChanged":false}},
  "instructions":"Use tool_gateway to search, describe and execute any available tool.",
  "protocolVersion":"2025-06-18","serverInfo":{"name":"mcp-gateway","version":"0.1.0"}}}
```

HTTP 200 in 6.9 s on a cold start, 0.95 s warm.

### 3.4 Claude Code

```
$ claude mcp list
mcp-gateway-aws: https://q5k50d7w2g.execute-api.us-east-1.amazonaws.com/mcp (HTTP) - ✔ Connected
mcp-gateway-aws: https://q5k50d7w2g.execute-api.us-east-1.amazonaws.com/mcp (HTTP) - ✔ Connected
mcp-gateway-aws: https://q5k50d7w2g.execute-api.us-east-1.amazonaws.com/mcp (HTTP) - ✔ Connected
```

### 3.5 End-to-end flow

`examples/try_gateway.py` run against the AWS endpoint with a Bearer header (it sends `x-api-key` by default, which
AWS rejects):

```
tools exposed:  ['tool_gateway']
search:         ['devtools.list_workflow_runs', 'devtools.get_workflow_run', 'devtools.list_issues']
describe:       ['repo', 'workflow', 'status', 'limit']
execute:        ok = True | result tokens = 180
long job:       submitted j_845433c9d9f442faa895 QUEUED
                finished SUCCEEDED
```

`data.run_backfill` is configured with `expected_duration_s: 2700` (45 min), so the gateway sent it to **Fargate**.
The ECS tasks, found by their `mgw:job_id` tag:

| Job | Fargate task | Exit code | Started → stopped (IST) |
|---|---|---|---|
| `j_398703bab44847b3800d` | 0.5 vCPU / 1 GB | 0 | 15:36:17 → 15:36:36 |
| `j_845433c9d9f442faa895` | 0.5 vCPU / 1 GB | 0 | 15:51:22 → 15:51:43 |

Result stored by the job:
`{"table": "analytics.orders", "partitions_rewritten": 31, "status": "complete"}`.

### 3.6 Registry sync

The sync Lambda runs after every deploy (`make sync-remote`), and its output was:

```json
{"servers": {"devtools":  {"ok": true, "tools": 18, "quarantined": 0, "tokens_if_exposed_directly": 2829},
             "workspace": {"ok": true, "tools": 19, "quarantined": 0, "tokens_if_exposed_directly": 2289},
             "data":      {"ok": true, "tools": 10, "quarantined": 0, "tokens_if_exposed_directly": 1159}},
 "total_tools": 47, "quarantined": [], "removed": [], "duration_s": 0.56}
```

Exposing all 47 tools directly would cost **6,277 tokens** of tool definitions per request. Through the gateway the
agent sees one tool.

### 3.7 Lambda health after the final deploy

From the `mcp-gateway-dev-api` CloudWatch logs (Claude Code connecting three times plus the full flow):

| Metric | Value |
|---|---|
| Invocations that timed out | **0** |
| `subscriptions/listen` requests held open | 0 |
| Warm request duration | 3–25 ms |
| Slowest requests (cold starts) | 2.7 s, 3.0 s, 4.5 s |

### 3.8 Tests

```
$ make check
All checks passed!                       (ruff)
69 passed in 4.40s                       (pytest)
top1 0.780  recall@3 0.940  recall@5 0.980   (retrieval eval)
```

---

## 4. Problems found and fixed

### 4.1 Image build failed: `exec format error`

| | |
|---|---|
| Symptom | `make deploy` stopped at `RUN pip install …` with `exec /bin/sh: exec format error`. Nothing reached AWS. |
| Cause | The image is arm64 (Graviton) and the build machine is x86_64, so it could not run arm64 binaries. |
| Fix | Install QEMU arm64 emulation once: `docker run --privileged --rm tonistiigi/binfmt --install arm64`. |
| Proof | `docker buildx inspect` lists `linux/arm64`, and three image builds and pushes succeeded. |

### 4.2 Every MCP request returned HTTP 500

| | |
|---|---|
| Symptom | `/health` worked, but every `/mcp` call returned `{"message":"Internal Server Error"}`, even with a valid key. Claude Code showed "Version negotiation probe timed out". |
| Evidence | Authorizer logs: `Duration: 5000.00 ms … Status: timeout` on every call, warm or cold, with no error logged. A direct invoke showed the handler did produce the right answer, but only at the 5 s limit. |
| Cause | The authorizer built the **whole gateway** (Bedrock embedder, index, upstream manager, SQS/SNS/ECS/S3 clients) inside the handler, on 256 MB, which is about 1/7 of a vCPU. Each timeout reset the sandbox, so it never warmed up, and API Gateway turns an authorizer timeout into a 500. |
| Fix | `entrypoints/aws.py`: the authorizer builds only an `Authenticator` (DynamoDB key store + SSM pepper). The authorizer and API functions now set up during Lambda's **init phase** (`_HANDLER`), which runs at full CPU outside the handler timeout. `lambda.tf`: authorizer at 512 MB / 10 s. |
| Proof | Run locally against the real DynamoDB and SSM: real key authorized in 0.27 s, fake key denied in 0.94 s. On AWS: real key 200, fake key 403. Test `test_authorizer_handler` now fails if the authorizer builds the full gateway. |

### 4.3 Long jobs failed with `launch_failed`

| | |
|---|---|
| Symptom | `data.run_backfill` finished `FAILED`. |
| Evidence | Job error: `AccessDeniedException … mcp-gateway-dev-worker is not authorized to perform: ecs:TagResource`. |
| Cause | The worker starts the Fargate task with a `mgw:job_id` tag, and tagging during `RunTask` needs `ecs:TagResource`, which the policy did not grant. |
| Fix | `iam.tf`: allow `ecs:TagResource` **only** with the condition `ecs:CreateAction = RunTask`. Terraform changed 3 IAM policies and nothing else. |
| Proof | The next two long jobs `SUCCEEDED`, with Fargate tasks exiting with code 0 (§3.5). |

### 4.4 Claude Code: "tools fetch failed — Request timed out"

| | |
|---|---|
| Symptom | Claude Code connected but could not list tools. The API Lambda logged 29 s timeouts and frequent cold starts. |
| Evidence | A new per-request log line showed the request that hung: `"rpc":"subscriptions/listen","protocol":"2026-07-28"` → `Duration: 29000.00 ms`. |
| Cause | With protocol 2026-07-28 the client opens a `subscriptions/listen` stream for change notifications. The MCP SDK holds it open indefinitely, which in Lambda runs until the timeout and throws away the warm sandbox. |
| Fix | `server.py`: `MCPServer(..., subscriptions=False)`. The gateway exposes one fixed tool and never sends change events, so nothing is lost. Clients are told `listChanged: false`, and a listen request gets an immediate `-32601 Method not found`. |
| Proof | New test `tests/test_no_subscriptions.py`: hangs without the fix (checked), passes with it. On AWS: 0 timeouts and 0 listen requests after the deploy, and Claude Code ✔ Connected 3 of 3. |

### 4.5 Smaller findings

| Finding | What to do |
|---|---|
| The first Claude Code entry held the literal placeholder `Bearer mgw_<id>_<secret>` | Create a real key with `mcp-gateway keys create` and re-add the server (done). |
| AWS accepts only `Authorization: Bearer`; `x-api-key` is for local use | Use Bearer in every AWS client. |
| `IMAGE_TAG` defaults to the git commit, so uncommitted changes reuse the old tag and the Lambdas keep the old code | Pass a unique tag: `make deploy ENV=dev IMAGE_TAG=<commit>-<timestamp>`, or commit first. |
| This machine's default AWS profile is a different account | Run AWS commands with `AWS_PROFILE=arun` (the deploy account). |

---

## 5. How to reproduce these checks

```bash
export AWS_PROFILE=arun AWS_REGION=us-east-1
U=https://q5k50d7w2g.execute-api.us-east-1.amazonaws.com
KEY='mgw_…'                                   # your key; never commit it

curl -s $U/health
curl -s -o /dev/null -w '%{http_code}\n' -X POST $U/mcp -d '{}'                               # 401
curl -s -o /dev/null -w '%{http_code}\n' -X POST $U/mcp -H 'Authorization: Bearer mgw_fake_x' -d '{}'   # 403
claude mcp list | grep mcp-gateway-aws                                                         # ✔ Connected

# Full flow (search, describe, execute, Fargate job). The script sends x-api-key, so swap the header for AWS:
sed 's/headers={"x-api-key": api_key()}/headers={"Authorization": "Bearer " + api_key()}/' \
  examples/try_gateway.py > /tmp/try_aws.py
MGW_DEV_API_KEY="$KEY" .venv/bin/python /tmp/try_aws.py $U/mcp

# Lambda health: timeouts and the per-request log line
aws logs tail /aws/lambda/mcp-gateway-dev-api --since 15m | grep -c 'Status: timeout'
aws logs tail /aws/lambda/mcp-gateway-dev-api --since 15m | grep '"msg":"request"'
aws logs tail /aws/lambda/mcp-gateway-dev-authorizer --since 15m | grep REPORT

# Fargate job tasks
aws ecs list-tasks --cluster mcp-gateway-dev-jobs --desired-status STOPPED
```

---

## 6. Not verified yet

| Item | Status |
|---|---|
| Webhook delivery from AWS (`callback_url`, signature, `X-MGW-Delivery-Id`) | Not tested on AWS; tested locally only. Needs a real HTTPS receiver in `webhook_domains`. |
| Alarm and $5 budget emails | The SNS subscriptions must be confirmed from both inboxes; delivery not checked. |
| Bedrock embeddings quality on AWS | Search ranked correctly for the test query; the full retrieval eval was run locally only. |
| A job longer than 30 minutes on AWS | The Fargate path works (§3.5), but the demo ran for 2 s. A real 30+ minute run has not been done. |
| Real upstream (GitHub MCP server) | Not configured yet. `gateway.aws.yaml` still has only the demo servers. |
| `prod` environment and the GitHub Actions deploy | Not deployed; every deploy so far was `make deploy` from a laptop. |
| Cold starts | 3–4.5 s on the first request after idle. Provisioned concurrency would remove them, but costs money even when idle. |
