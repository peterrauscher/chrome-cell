# chrome-cell: one entry point for building, testing and running the platform locally.
# Component details live in their own build files (operator/Makefile, gateway/pyproject.toml);
# these targets delegate to them.

IMAGE_REPO ?= ghcr.io/peterrauscher/chrome-cell
# Tag of the locally built images that compose, k3d and the e2e suites run.
TAG ?= dev
# Tag install-yaml pins the operator and gateway images to.
IMAGE_TAG ?= latest
# Extra pytest arguments for the e2e suites, e.g. E2E_ARGS='-k lock'.
E2E_ARGS ?=

# golangci-lint must load packages with the Go release the operator targets.
OPERATOR_GOTOOLCHAIN := go$(shell awk '/^go /{print $$2; exit}' operator/go.mod)

.DEFAULT_GOAL := help

##@ General

.PHONY: help
help: ## Show this help.
	@awk 'BEGIN {FS = ":.*##"; printf "Usage: make \033[36m<target>\033[0m\n"} \
		/^[a-zA-Z0-9_-]+:.*?##/ { printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2 } \
		/^##@/ { printf "\n\033[1m%s\033[0m\n", substr($$0, 5) }' $(MAKEFILE_LIST)

##@ Build

.PHONY: build build-cell build-gateway build-operator
build: build-cell build-gateway build-operator ## Build all three images, tagged TAG (default dev).

build-cell: ## Build the cell image.
	docker build -t $(IMAGE_REPO):$(TAG) cell

build-gateway: ## Build the gateway image.
	docker build -t $(IMAGE_REPO)-gateway:$(TAG) gateway

build-operator: ## Build the operator image.
	$(MAKE) -C operator docker-build IMG=$(IMAGE_REPO)-operator:$(TAG)

.PHONY: install-yaml
install-yaml: ## Render operator/dist/install.yaml with both images pinned to IMAGE_TAG.
	$(MAKE) -C operator kustomize
	cd operator/config/gateway && ../../bin/kustomize edit set image \
		gateway=$(IMAGE_REPO)-gateway:$(IMAGE_TAG)
	$(MAKE) -C operator build-installer IMG=$(IMAGE_REPO)-operator:$(IMAGE_TAG)

##@ Run locally

.PHONY: up down logs
up: ## Start the compose stack (two cells + gateway) on http://localhost:8080.
	docker compose up --detach --wait
	@echo "chrome-cell is up: http://localhost:$${GATEWAY_PORT:-8080}"

down: ## Stop the compose stack.
	docker compose down

logs: ## Follow the compose stack's logs.
	docker compose logs --follow

.PHONY: k3d-up k3d-down
k3d-up: ## Create the local k3d cluster chrome-cell-local (gateway on 127.0.0.1:K3D_GATEWAY_PORT, default 8081).
	hack/k3d.sh up

k3d-down: ## Delete the local k3d cluster.
	hack/k3d.sh down

##@ Test

.PHONY: test test-gateway test-operator
test: test-gateway test-operator ## Run the unit tests.

test-gateway: ## Gateway unit tests.
	cd gateway && uv run --frozen pytest -q

test-operator: ## Operator unit and envtest tests.
	$(MAKE) -C operator test

.PHONY: e2e e2e-k8s
e2e: ## End-to-end suite against the compose stack; uses the built images, never builds.
	test/e2e/compose.sh $(E2E_ARGS)

e2e-k8s: ## End-to-end suite against a throwaway k3d cluster; uses the built images.
	test/e2e/k8s.sh $(E2E_ARGS)

##@ Lint and format

.PHONY: lint lint-gateway lint-operator lint-e2e lint-shell lint-manifests
lint: lint-gateway lint-operator lint-e2e lint-shell lint-manifests ## Run every linter.

lint-gateway: ## Ruff over the gateway.
	cd gateway && uv run --frozen ruff check . && uv run --frozen ruff format --check .

lint-operator: ## golangci-lint over the operator.
	GOTOOLCHAIN=$(OPERATOR_GOTOOLCHAIN) $(MAKE) -C operator lint

lint-e2e: ## Ruff over the e2e suite.
	cd test/e2e && uv run --frozen ruff check . && uv run --frozen ruff format --check .

lint-shell: ## ShellCheck every shell script in the repo.
	hack/lint-shell.sh

lint-manifests: ## Render every kustomization with the operator's pinned kustomize.
	$(MAKE) -C operator kustomize
	hack/lint-manifests.sh

.PHONY: fmt
fmt: ## Format Go and Python sources.
	$(MAKE) -C operator fmt
	cd gateway && uv run --frozen ruff format .
	cd test/e2e && uv run --frozen ruff format .

##@ Cleanup

.PHONY: clean
clean: ## Remove the compose stack with its volumes, e2e artifacts, caches and rendered installs.
	docker compose down --volumes --remove-orphans
	rm -rf artifacts .cache operator/dist
