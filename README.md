# MCP Gateway

One MCP tool in front of all your MCP servers. Agents **search** a central tool registry, **describe** only the
tools they need, and **execute** them through the gateway. They stop paying, on every model request, for
hundreds of tool definitions they never use.

* **Token and cost reduction**: a constant ~568-token tool instead of every upstream definition. On the
  47-tool sample catalog: −57% input tokens, −51% cost (−76% with prompt caching), growing with catalog size.
* **Semantic tool search**: hybrid ranking (Bedrock Titan v2 embeddings + BM25 + name + action intent, fused with
  RRF), multi-intent query splitting, permission-aware results.
* **Code action**: a sandboxed script calls read-only tools and returns only what it prints.
* **One execution path**: argument validation, normalized responses from every server, trimming to a token
  budget, destructive-action confirmation, retries and circuit breakers.
* **Long-running tools**: jobs on SQS → Lambda or Fargate (no time limit), polling hints, cancel, idempotency,
  signed webhooks via SNS.
* **Measurement built in**: live token/USD savings vs direct exposure, live selection accuracy (hit@k, MRR),
  offline retrieval eval with a CI gate, direct-vs-dynamic benchmark (free simulation or real Claude runs).
* **Everyone's own account**: people connect their own token or sign in on `/connect`; no shared fallback.
* **Security**: API keys (peppered hashes) or Cognito sign-in, roles and tenants, tool-poisoning quarantine, schema pinning,
  rate limits, audit logs, secret redaction.
* **Very low cost on AWS**: API Gateway HTTP API + Lambda + DynamoDB + S3, scale-to-zero, no VPC/NAT, $5 budget
  alarm; Terraform and GitHub Actions (OIDC) included.

## Documentation

| Document | Contents |
|---|---|
| [docs/01-architecture-and-decisions.md](docs/01-architecture-and-decisions.md) | Architecture, every flow with diagrams (auth, sync, search, execute, jobs > 30 min, webhooks, metering), data layout, 29 development decisions, security model |
| [docs/02-deployment-guide.md](docs/02-deployment-guide.md) | Local run, AWS bootstrap, GitHub setup, first deploy, keys, connecting agents, operations, troubleshooting |
| [docs/03-features-and-limitations.md](docs/03-features-and-limitations.md) | Feature list, functionality reference, measured results, 44 documented limitations, verification status |
| [docs/04-benefits.md](docs/04-benefits.md) | Cost and accuracy benefits, governance, operations, developer experience |
| [docs/05-local-development-and-testing.md](docs/05-local-development-and-testing.md) | Local setup: how local differs from production, then every setup step with expected output |
| [docs/06-testing-and-debugging.md](docs/06-testing-and-debugging.md) | Manual flow checks, webhooks, test suite and fixtures, eval and benchmark, Lambda image emulator, debugging |
| [docs/07-aws-deployment-verification.md](docs/07-aws-deployment-verification.md) | Live `dev` deployment on AWS: what was deployed, test evidence, 4 problems found and fixed, what is not verified yet |

## Quick start (local)

```bash
make install            # Python 3.12 venv with dev extras
cp .env.example .env
make check              # lint + 243 tests + retrieval accuracy gate
make dev                # http://127.0.0.1:8080/mcp with 3 sample upstream servers (47 tools)
.venv/bin/python examples/try_gateway.py   # smoke test: search, describe, execute, long job
make bench              # free direct-vs-dynamic comparison → eval/reports/benchmark.html
```

```bash
claude mcp add --transport http mcp-gateway http://127.0.0.1:8080/mcp --header "x-api-key: <MGW_DEV_API_KEY>"
```

Deploying to AWS: follow [docs/02-deployment-guide.md](docs/02-deployment-guide.md) (`terraform` bootstrap once,
then push to `main` or `make deploy ENV=dev`).

## The tool agents see

```jsonc
{"action": "search",   "query": "post a message to the deploys channel", "include_schema": true}
{"action": "describe", "tools": ["workspace.slack_send_message"]}
{"action": "execute",  "tool": "workspace.slack_send_message", "arguments": {"channel": "#deploys", "text": "…"}}
{"action": "code",     "code": "rows = call('data.list_tables', {})['tables']\nprint([r['name'] for r in rows])"}
{"action": "job",      "job_id": "j_…", "op": "status"}          // for long-running tools
```

## Layout

```
src/mcp_gateway/   application (server, gateway, registry, search, upstream, execution, jobs, auth, metrics, storage)
examples/          sample upstream MCP servers (devtools, workspace, data)
config/            gateway.yaml (local), gateway.aws.yaml (deployed)
eval/              datasets, retrieval eval, benchmark
tests/             243 tests: unit, moto-backed AWS, MCP over HTTP, Lambda handler
infra/terraform/   bootstrap, gateway module, dev/prod environments
.github/workflows/ ci, deploy, llm-benchmark
docs/              architecture, deployment, features and limitations, benefits
```
