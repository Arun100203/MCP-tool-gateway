"""AWS adapters against moto (no real AWS calls)."""

from __future__ import annotations

import json
import os

import boto3
import pytest
from moto import mock_aws

from mcp_gateway.jobs.backends import SnsNotifier, SqsDispatcher
from mcp_gateway.models import ApiKeyRecord, Job, JobEvent, JobStatus, ToolRecord

REGION = "us-east-1"


@pytest.fixture
def aws_env(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": REGION,
                 "AWS_SESSION_TOKEN": "testing"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=REGION)
        ddb.create_table(TableName="mgw", BillingMode="PAY_PER_REQUEST",
                         AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                               {"AttributeName": "sk", "AttributeType": "S"}],
                         KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
                                    {"AttributeName": "sk", "KeyType": "RANGE"}])
        boto3.client("s3", region_name=REGION).create_bucket(Bucket="mgw-bucket")
        yield


def test_dynamo_store_registry_jobs_usage(aws_env):
    from mcp_gateway.storage.aws import DynamoStore, S3BlobStore

    store = DynamoStore("mgw", REGION)
    store.put_tools([ToolRecord(id="a.b", server="a", name="b", tokens_full=10)])
    assert store.get_tool("a.b").tokens_full == 10 and len(store.list_tools()) == 1

    job = Job(tenant="t1", subject="s", tool_id="a.b")
    store.create_job(job)
    assert [j.job_id for j in store.list_active_jobs()] == [job.job_id]
    assert store.update_job(job.job_id, expect={JobStatus.RUNNING}, message="x") is None  # condition fails
    running = store.update_job(job.job_id, expect={JobStatus.QUEUED}, status=JobStatus.RUNNING)
    assert running.status is JobStatus.RUNNING
    store.update_job(job.job_id, status=JobStatus.SUCCEEDED)
    assert store.list_active_jobs() == []
    assert store.list_jobs("t1")[0].job_id == job.job_id

    assert store.claim_idempotency("t1", "k", job.job_id, 60) is None
    assert store.claim_idempotency("t1", "k", "other", 60) == job.job_id

    store.add_usage("t1", "2026-12-19", {"calls": 1, "saved_tokens": 100})
    store.add_usage("t1", "2026-12-19", {"calls": 2, "saved_tokens": 50})
    row = store.get_usage("t1", ["2026-12-19"])[0]
    assert row["calls"] == 3 and row["saved_tokens"] == 150

    store.put_key(ApiKeyRecord(key_id="k1", key_hash="h", tenant="t1", subject="s"))
    assert store.get_key("k1").tenant == "t1"
    assert store.incr_window("w", 60) == 1 and store.incr_window("w", 60) == 2
    store.cache_put("c", "v", 60)
    assert store.cache_get("c") == "v"
    store.record_duration("a.b", 3.0)
    assert store.get_durations("a.b") == [3.0]

    blobs = S3BlobStore("mgw-bucket", REGION)
    blobs.put_bytes("x/y.json", b"{}")
    assert blobs.get_bytes("x/y.json") == b"{}" and blobs.etag("x/y.json")
    assert blobs.get_bytes("missing") is None and blobs.etag("missing") is None


def test_sqs_and_sns_backends(aws_env):
    sqs = boto3.client("sqs", region_name=REGION)
    url = sqs.create_queue(QueueName="jobs")["QueueUrl"]
    SqsDispatcher(url, REGION).dispatch("j_1")
    msg = sqs.receive_message(QueueUrl=url)["Messages"][0]
    assert json.loads(msg["Body"]) == {"job_id": "j_1"}
    arn = boto3.client("sns", region_name=REGION).create_topic(Name="events")["TopicArn"]
    SnsNotifier(arn, REGION).publish(JobEvent(event="job.succeeded", job_id="j_1", tenant="t", tool="a.b",
                                              status="SUCCEEDED"))


def test_worker_handler_reports_partial_failures(monkeypatch, container):
    from mcp_gateway.entrypoints import aws

    monkeypatch.setattr(aws, "get_container", lambda: container)
    event = {"Records": [{"messageId": "m1", "body": json.dumps({"job_id": "j_missing"})},
                         {"messageId": "m2", "body": "not json"}]}
    assert aws.worker_handler(event, None) == {"batchItemFailures": [{"itemIdentifier": "m2"}]}


def test_authorizer_handler(monkeypatch, container):
    from mcp_gateway.entrypoints import aws

    monkeypatch.setattr(aws, "_authn", container.auth)  # the authorizer builds only an Authenticator
    monkeypatch.setattr(aws, "get_container", lambda: pytest.fail("authorizer must not build the full container"))
    raw, _ = container.auth.api_keys.create("acme", "bot", ["engineer"])
    ok = aws.authorizer_handler({"headers": {"Authorization": f"Bearer {raw}"}}, None)
    assert ok["isAuthorized"] and ok["context"]["tenant"] == "acme"
    assert aws.authorizer_handler({"headers": {}}, None) == {"isAuthorized": False}
    os.environ.pop("X", None)


def test_bulk_embedding_waits_out_throttling_but_a_query_fails_fast(monkeypatch):
    import io
    import json

    import pytest
    from botocore.exceptions import ClientError

    from mcp_gateway.search import embeddings

    monkeypatch.setattr(embeddings.time, "sleep", lambda s: None)
    emb = embeddings.BedrockTitanEmbedder("us-east-1", dim=256)
    calls = []

    class Client:
        def invoke_model(self, **kw):
            calls.append(kw)
            if len(calls) <= 3:
                raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "InvokeModel")
            return {"body": io.BytesIO(json.dumps({"embedding": [1.0] + [0.0] * 255}).encode())}

    emb._client = Client()
    with pytest.raises(ClientError):
        emb.embed(["one query"])
    assert len(calls) == 1
    assert emb.embed(["a", "b", "c"]).shape == (3, 256)
