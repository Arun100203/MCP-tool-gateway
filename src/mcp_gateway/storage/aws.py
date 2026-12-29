"""DynamoDB (single-table, on-demand) Store and S3 BlobStore.

Table layout (pk / sk), every item may carry `expires_at` (DynamoDB TTL attribute):

    TOOL               <tool_id>              registry record (doc)
    JOB#<id>           JOB                    job (doc, ver for optimistic locking)
    ACTIVE             <job_id>               marker while a job is not terminal (sweeper reads it)
    TJOBS#<tenant>     <created>#<job_id>     per-tenant job index
    IDEM#<tenant>#<k>  IDEM                   idempotency reservation -> job_id
    KEY#<key_id>       KEY                    API key (hash only)
    CRED#<owner hash>  <server>               a person's own upstream credential (encrypted by the application)
    USAGE#<tenant>     DAY#<yyyy-mm-dd>       numeric counters (ADD)
    CACHE#<key>        C                      cache entry
    RATE#<key>         W                      fixed-window counter
    STATS#<tool_id>    D                      recent durations
"""

from __future__ import annotations

import json
import time
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from mcp_gateway.models import TERMINAL_STATES, ApiKeyRecord, Job, JobStatus, ToolRecord

JOB_TTL_S = 30 * 86400  # job records hold arguments and a summary, so they are not kept for ever

_MAX_DURATIONS = 50


def _cond_failed(e: ClientError) -> bool:
    return e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


class DynamoStore:
    def __init__(self, table_name: str, region: str, endpoint_url: str | None = None) -> None:
        self.table = boto3.resource("dynamodb", region_name=region, endpoint_url=endpoint_url).Table(table_name)

    def ensure_table(self) -> None:
        """Create the table if missing (DynamoDB Local only; in AWS, Terraform owns the table)."""
        client = self.table.meta.client
        try:
            client.describe_table(TableName=self.table.name)
        except client.exceptions.ResourceNotFoundException:
            client.create_table(
                TableName=self.table.name, BillingMode="PAY_PER_REQUEST",
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                      {"AttributeName": "sk", "AttributeType": "S"}],
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}])
            client.get_waiter("table_exists").wait(TableName=self.table.name)

    # helpers
    def _get(self, pk: str, sk: str) -> dict[str, Any] | None:
        item = self.table.get_item(Key={"pk": pk, "sk": sk}, ConsistentRead=True).get("Item")
        if item and "expires_at" in item and int(item["expires_at"]) < time.time():
            return None
        return item

    def _query_all(self, pk: str, **kw: Any) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        args: dict[str, Any] = {"KeyConditionExpression": Key("pk").eq(pk), **kw}
        while True:
            resp = self.table.query(**args)
            items.extend(resp.get("Items", []))
            lek = resp.get("LastEvaluatedKey")
            if not lek or ("Limit" in kw and len(items) >= kw["Limit"]):
                return items
            args["ExclusiveStartKey"] = lek

    # Registry
    def put_tools(self, tools: list[ToolRecord]) -> None:
        with self.table.batch_writer() as bw:
            for t in tools:
                bw.put_item(Item={"pk": "TOOL", "sk": t.id, "doc": t.model_dump_json()})

    def delete_tools(self, tool_ids: list[str]) -> None:
        with self.table.batch_writer() as bw:
            for tid in tool_ids:
                bw.delete_item(Key={"pk": "TOOL", "sk": tid})

    def get_tool(self, tool_id: str) -> ToolRecord | None:
        item = self._get("TOOL", tool_id)
        return ToolRecord.model_validate_json(item["doc"]) if item else None

    def list_tools(self) -> list[ToolRecord]:
        return [ToolRecord.model_validate_json(i["doc"]) for i in self._query_all("TOOL")]

    # Jobs
    def create_job(self, job: Job) -> None:
        self.table.put_item(
            Item={"pk": f"JOB#{job.job_id}", "sk": "JOB", "doc": job.model_dump_json(), "ver": 1,
                  "expires_at": int(time.time() + JOB_TTL_S)},
            ConditionExpression="attribute_not_exists(pk)",
        )
        self.table.put_item(Item={"pk": "ACTIVE", "sk": job.job_id})
        self.table.put_item(
            Item={
                "pk": f"TJOBS#{job.tenant}",
                "sk": f"{job.created_at:016.3f}#{job.job_id}",
                "job_id": job.job_id,
                "expires_at": int(time.time() + JOB_TTL_S),
            }
        )

    def get_job(self, job_id: str) -> Job | None:
        item = self._get(f"JOB#{job_id}", "JOB")
        return Job.model_validate_json(item["doc"]) if item else None

    def update_job(self, job_id: str, expect: set[JobStatus] | None = None, **fields: Any) -> Job | None:
        for _ in range(5):
            item = self._get(f"JOB#{job_id}", "JOB")
            if not item:
                return None
            job = Job.model_validate_json(item["doc"])
            if expect is not None and job.status not in expect:
                return None
            new = Job.model_validate({**job.model_dump(), **fields})
            ver = int(item.get("ver", 1))
            try:
                self.table.put_item(
                    Item={"pk": f"JOB#{job_id}", "sk": "JOB", "doc": new.model_dump_json(), "ver": ver + 1,
                          "expires_at": int(time.time() + JOB_TTL_S)},
                    ConditionExpression="ver = :v",
                    ExpressionAttributeValues={":v": ver},
                )
            except ClientError as e:
                if _cond_failed(e):
                    continue
                raise
            if new.status in TERMINAL_STATES:
                self.table.delete_item(Key={"pk": "ACTIVE", "sk": job_id})
            return new
        return None

    def claim_idempotency(self, tenant: str, key: str, job_id: str, ttl_s: int) -> str | None:
        pk = f"IDEM#{tenant}#{key}"
        try:
            self.table.put_item(
                Item={"pk": pk, "sk": "IDEM", "job_id": job_id, "expires_at": int(time.time() + ttl_s)},
                ConditionExpression="attribute_not_exists(pk) OR expires_at < :now",
                ExpressionAttributeValues={":now": int(time.time())},
            )
            return None
        except ClientError as e:
            if not _cond_failed(e):
                raise
        item = self._get(pk, "IDEM")
        return str(item["job_id"]) if item else None

    def list_active_jobs(self) -> list[Job]:
        jobs = []
        for marker in self._query_all("ACTIVE"):
            j = self.get_job(marker["sk"])
            if j and j.status not in TERMINAL_STATES:
                jobs.append(j)
            elif j is None or j.status in TERMINAL_STATES:
                self.table.delete_item(Key={"pk": "ACTIVE", "sk": marker["sk"]})
        return jobs

    def list_jobs(self, tenant: str, limit: int = 20) -> list[Job]:
        resp = self.table.query(KeyConditionExpression=Key("pk").eq(f"TJOBS#{tenant}"), ScanIndexForward=False,
                                Limit=limit)
        jobs = [self.get_job(i["job_id"]) for i in resp.get("Items", [])]
        return [j for j in jobs if j]

    # API keys
    def put_key(self, rec: ApiKeyRecord) -> None:
        self.table.put_item(Item={"pk": f"KEY#{rec.key_id}", "sk": "KEY", "doc": rec.model_dump_json(),
                                  "tenant": rec.tenant})

    def get_key(self, key_id: str) -> ApiKeyRecord | None:
        item = self._get(f"KEY#{key_id}", "KEY")
        return ApiKeyRecord.model_validate_json(item["doc"]) if item else None

    def list_keys(self, tenant: str | None = None) -> list[ApiKeyRecord]:
        # Admin-only, rare: a filtered scan is acceptable at this volume.
        items: list[dict[str, Any]] = []
        args: dict[str, Any] = {"FilterExpression": "sk = :k", "ExpressionAttributeValues": {":k": "KEY"}}
        while True:
            resp = self.table.scan(**args)
            items.extend(resp.get("Items", []))
            if not resp.get("LastEvaluatedKey"):
                break
            args["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        recs = [ApiKeyRecord.model_validate_json(i["doc"]) for i in items]
        return [r for r in recs if tenant is None or r.tenant == tenant]

    # People's own upstream credentials (already encrypted)
    def get_credential(self, owner: str, server: str) -> str | None:
        item = self._get(f"CRED#{owner}", server)
        return str(item["v"]) if item else None

    def put_credential(self, owner: str, server: str, blob: str, replaces: str | None = None) -> bool:
        cond: dict[str, Any] = {} if replaces is None else {
            "ConditionExpression": "v = :old", "ExpressionAttributeValues": {":old": replaces}}
        try:
            self.table.put_item(Item={"pk": f"CRED#{owner}", "sk": server, "v": blob}, **cond)
        except ClientError as e:
            if _cond_failed(e):
                return False
            raise
        return True

    def delete_credential(self, owner: str, server: str) -> bool:
        resp = self.table.delete_item(Key={"pk": f"CRED#{owner}", "sk": server}, ReturnValues="ALL_OLD")
        return bool(resp.get("Attributes"))

    def list_credentials(self, owner: str) -> list[str]:
        return sorted(str(i["sk"]) for i in self._query_all(f"CRED#{owner}"))

    # Usage
    def add_usage(self, tenant: str, day: str, counters: dict[str, int]) -> None:
        if not counters:
            return
        names = {f"#c{i}": k for i, k in enumerate(counters)}
        values = {f":v{i}": int(v) for i, v in enumerate(counters.values())}
        expr = "ADD " + ", ".join(f"#c{i} :v{i}" for i in range(len(counters)))
        self.table.update_item(Key={"pk": f"USAGE#{tenant}", "sk": f"DAY#{day}"}, UpdateExpression=expr,
                               ExpressionAttributeNames=names, ExpressionAttributeValues=values)

    def get_usage(self, tenant: str | None, days: list[str]) -> list[dict[str, Any]]:
        tenants = [tenant] if tenant else self._usage_tenants()
        out = []
        for t in tenants:
            for d in days:
                item = self._get(f"USAGE#{t}", f"DAY#{d}")
                if item:
                    counters = {k: int(v) for k, v in item.items() if k not in ("pk", "sk")}
                    out.append({"tenant": t, "day": d, **counters})
        return out

    def _usage_tenants(self) -> list[str]:
        keys = self.list_keys()
        return sorted({k.tenant for k in keys} | {"default"})

    # Cache / windows / stats
    def cache_get(self, key: str) -> str | None:
        item = self._get(f"CACHE#{key}", "C")
        return str(item["v"]) if item else None

    def cache_pop(self, key: str) -> str | None:
        old = self.table.delete_item(Key={"pk": f"CACHE#{key}", "sk": "C"}, ReturnValues="ALL_OLD").get("Attributes")
        return str(old["v"]) if old and int(old["expires_at"]) >= time.time() else None

    def cache_put(self, key: str, value: str, ttl_s: int) -> None:
        if len(value) > 350_000:  # stay under the 400 KB item limit
            return
        self.table.put_item(Item={"pk": f"CACHE#{key}", "sk": "C", "v": value,
                                  "expires_at": int(time.time() + ttl_s)})

    def incr_window(self, key: str, ttl_s: int) -> int:
        resp = self.table.update_item(
            Key={"pk": f"RATE#{key}", "sk": "W"},
            UpdateExpression="ADD n :one SET expires_at = if_not_exists(expires_at, :exp)",
            ExpressionAttributeValues={":one": 1, ":exp": int(time.time() + ttl_s)},
            ReturnValues="UPDATED_NEW",
        )
        return int(resp["Attributes"]["n"])

    def record_duration(self, tool_id: str, seconds: float) -> None:
        cur = self.get_durations(tool_id)
        cur.append(float(seconds))
        cur = cur[-_MAX_DURATIONS:]
        self.table.put_item(Item={"pk": f"STATS#{tool_id}", "sk": "D", "d": json.dumps(cur)})

    def get_durations(self, tool_id: str) -> list[float]:
        item = self._get(f"STATS#{tool_id}", "D")
        return [float(x) for x in json.loads(item["d"])] if item else []


class S3BlobStore:
    def __init__(self, bucket: str, region: str, prefix: str = "") -> None:
        self.bucket = bucket
        self.prefix = prefix.strip("/") + "/" if prefix else ""
        self.s3 = boto3.client("s3", region_name=region)

    def _k(self, key: str) -> str:
        return self.prefix + key

    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self.s3.put_object(Bucket=self.bucket, Key=self._k(key), Body=data, ContentType=content_type,
                           ServerSideEncryption="AES256")

    def get_bytes(self, key: str) -> bytes | None:
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=self._k(key))["Body"].read()
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise

    def etag(self, key: str) -> str | None:
        try:
            return self.s3.head_object(Bucket=self.bucket, Key=self._k(key))["ETag"].strip('"')
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
                return None
            raise

    def presign(self, key: str, expires_s: int = 900) -> str | None:
        return self.s3.generate_presigned_url("get_object", Params={"Bucket": self.bucket, "Key": self._k(key)},
                                              ExpiresIn=expires_s)
