# One image for every runtime: the six Lambda functions (select the handler with the image CMD override)
# and the Fargate long-job runner (ECS overrides the entry point). Built for arm64 (Graviton: ~20% cheaper).
#
#   docker buildx build --platform linux/arm64 -t mcp-gateway:dev .
#
FROM public.ecr.aws/lambda/python:3.12 AS build
COPY pyproject.toml README.md /build/
COPY src /build/src
# --no-compile: no .pyc files in the image (the minimal base image has no `find` to clean them up afterwards).
RUN pip install --no-cache-dir --no-compile --target /asset /build

FROM public.ecr.aws/lambda/python:3.12
# boto3 is bundled (pinned by pyproject) rather than taken from the runtime: the Fargate runner starts python
# directly, outside the Lambda bootstrap, so it must not depend on the runtime's own site-packages.
COPY --from=build /asset ${LAMBDA_TASK_ROOT}
COPY config ${LAMBDA_TASK_ROOT}/config
# Demo upstream servers, used by the in-process upstreams in config/gateway.aws.yaml. Remove for real deployments.
COPY examples ${LAMBDA_TASK_ROOT}/examples
ENV PYTHONPATH=${LAMBDA_TASK_ROOT} \
    PYTHONDONTWRITEBYTECODE=1 \
    MGW_BACKEND=aws \
    MGW_CONFIG_PATH=${LAMBDA_TASK_ROOT}/config/gateway.aws.yaml
# Default handler; Terraform sets image_config.command per function.
CMD ["mcp_gateway.entrypoints.aws.http_handler"]
