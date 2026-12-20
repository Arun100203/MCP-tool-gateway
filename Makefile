SHELL := /bin/bash
PY ?= .venv/bin/python
ENV ?= dev
REGION ?= us-east-1
TF_DIR := infra/terraform/envs/$(ENV)
IMAGE_TAG ?= $(shell git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S)

.PHONY: help install lint test eval bench check dev compose build tf-init plan deploy sync-remote smoke

help:            ## Show targets
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-14s %s\n", $$1, $$2}'

install:         ## Create .venv and install with dev extras
	python3.12 -m venv .venv && .venv/bin/pip install -U pip && .venv/bin/pip install -e '.[dev]'

lint:            ## Ruff
	$(PY) -m ruff check src tests eval examples

test:            ## Unit, integration (moto) and over-the-wire tests
	$(PY) -m pytest -q

eval:            ## Retrieval accuracy with CI gate
	.venv/bin/mcp-gateway eval --min-recall-at-3 0.9

bench:           ## Free simulated direct-vs-dynamic comparison (HTML report in eval/reports)
	.venv/bin/mcp-gateway bench

check: lint test eval   ## Everything CI runs

PORT ?= 8080

dev:             ## Run the gateway locally (PORT=8080 by default, e.g. make dev PORT=8090)
	.venv/bin/mcp-gateway serve --port $(PORT)

compose:         ## Gateway + DynamoDB Local in Docker
	docker compose up --build

build:           ## Build the arm64 image
	docker buildx build --platform linux/arm64 -t mcp-gateway:$(IMAGE_TAG) --load .

tf-init:
	terraform -chdir=$(TF_DIR) init -backend-config=backend.hcl

plan: tf-init    ## terraform plan (ENV=dev|prod)
	terraform -chdir=$(TF_DIR) plan -var image_tag=$(IMAGE_TAG)

deploy: tf-init  ## Build, push to ECR and apply (ENV=dev|prod). CI normally does this.
	$(eval REPO := $(shell terraform -chdir=infra/terraform/bootstrap output -raw ecr_repository_url))
	aws ecr get-login-password --region $(REGION) | docker login --username AWS --password-stdin $(firstword $(subst /, ,$(REPO)))
	docker buildx build --platform linux/arm64 --provenance=false -t $(REPO):$(IMAGE_TAG) --push .
	terraform -chdir=$(TF_DIR) apply -auto-approve -var image_tag=$(IMAGE_TAG)
	$(MAKE) sync-remote smoke

sync-remote:     ## Run the registry sync Lambda once
	aws lambda invoke --region $(REGION) --function-name $$(terraform -chdir=$(TF_DIR) output -raw sync_function_name) /dev/stdout

smoke:           ## Health check the deployed endpoint
	curl -fsS $$(terraform -chdir=$(TF_DIR) output -raw health_url) && echo
