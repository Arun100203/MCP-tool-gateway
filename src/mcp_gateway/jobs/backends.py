"""Pluggable job infrastructure: dispatch (SQS / in-process), notify (SNS / direct), launch (ECS Fargate / none)."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from typing import Any, Protocol

from mcp_gateway.logging import get_logger, log_event
from mcp_gateway.models import JobEvent

log = get_logger(__name__)


class Dispatcher(Protocol):
    def dispatch(self, job_id: str) -> None: ...


class Notifier(Protocol):
    def publish(self, event: JobEvent) -> None: ...


class Launcher(Protocol):
    def launch(self, job_id: str) -> str: ...
    def stop(self, task_ref: str, reason: str) -> None: ...


# ----------------------------------------------------------------------------------------------------------- AWS
class SqsDispatcher:
    def __init__(self, queue_url: str, region: str) -> None:
        import boto3

        self.queue_url = queue_url
        self.sqs = boto3.client("sqs", region_name=region)

    def dispatch(self, job_id: str) -> None:
        self.sqs.send_message(QueueUrl=self.queue_url, MessageBody=json.dumps({"job_id": job_id}))


class SnsNotifier:
    def __init__(self, topic_arn: str, region: str) -> None:
        import boto3

        self.topic_arn = topic_arn
        self.sns = boto3.client("sns", region_name=region)

    def publish(self, event: JobEvent) -> None:
        self.sns.publish(
            TopicArn=self.topic_arn,
            Message=event.model_dump_json(),
            MessageAttributes={
                "event": {"DataType": "String", "StringValue": event.event},
                "tenant": {"DataType": "String", "StringValue": event.tenant},
                "has_callback": {"DataType": "String", "StringValue": "yes" if event.callback_url else "no"},
            },
        )


class FargateLauncher:
    """Starts one Fargate task per long job. No idle cost: you pay per second while the task runs."""

    def __init__(self, cluster: str, task_definition: str, container: str, subnets: list[str],
                 security_groups: list[str], region: str) -> None:
        import boto3

        self.ecs = boto3.client("ecs", region_name=region)
        self.cluster, self.task_definition, self.container = cluster, task_definition, container
        self.subnets, self.security_groups = subnets, security_groups

    def launch(self, job_id: str) -> str:
        resp = self.ecs.run_task(
            cluster=self.cluster,
            taskDefinition=self.task_definition,
            launchType="FARGATE",
            count=1,
            networkConfiguration={"awsvpcConfiguration": {
                "subnets": self.subnets, "securityGroups": self.security_groups, "assignPublicIp": "ENABLED"}},
            overrides={"containerOverrides": [{"name": self.container,
                                               "environment": [{"name": "MGW_JOB_ID", "value": job_id}]}]},
            tags=[{"key": "mgw:job_id", "value": job_id}],
            propagateTags="TASK_DEFINITION",
        )
        if resp.get("failures"):
            raise RuntimeError(f"run_task failed: {resp['failures']}")
        return resp["tasks"][0]["taskArn"]

    def stop(self, task_ref: str, reason: str) -> None:
        self.ecs.stop_task(cluster=self.cluster, task=task_ref, reason=reason[:250])


# --------------------------------------------------------------------------------------------------------- local
class LocalDispatcher:
    """Runs jobs in a background thread with its own event loop (local development only)."""

    def __init__(self) -> None:
        self.handler: Callable[[str], Any] | None = None
        self.threads: list[threading.Thread] = []

    def dispatch(self, job_id: str) -> None:
        if self.handler is None:
            raise RuntimeError("LocalDispatcher has no handler")
        handler = self.handler

        def run() -> None:
            try:
                asyncio.run(handler(job_id))
            except Exception as e:  # noqa: BLE001
                log_event(log, "local job crashed", job_id=job_id, error=repr(e))

        t = threading.Thread(target=run, name=f"job-{job_id}", daemon=True)
        self.threads.append(t)
        t.start()

    def join(self, timeout: float = 30) -> None:
        for t in self.threads:
            t.join(timeout)


class LocalNotifier:
    """Delivers webhooks directly (instead of SNS -> notifier Lambda) and keeps events for inspection."""

    def __init__(self, deliver: Callable[[JobEvent], None] | None = None) -> None:
        self.events: list[JobEvent] = []
        self.deliver = deliver

    def publish(self, event: JobEvent) -> None:
        self.events.append(event)
        log_event(log, "job event", **event.model_dump(exclude={"callback_url"}))
        if self.deliver and event.callback_url:
            try:
                self.deliver(event)
            except Exception as e:  # noqa: BLE001
                log_event(log, "local webhook delivery failed", error=repr(e), job_id=event.job_id)
