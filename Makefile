.PHONY: test lint worker-image test-docker certify runtime-image load-profile

test:
	python3 -m pytest -q

lint:
	ruff check src tests tools && ruff format --check src tests tools

# :latest is what tests and local development use; production names the
# versioned tag (deploy/production/runtime.yaml), and the infrastructure builds it.
worker-image:
	docker build -f docker/worker.Dockerfile -t crowsnest-runtime-worker:latest -t crowsnest-runtime-worker:$(VERSION) docker

test-docker: worker-image
	CROWSNEST_DOCKER_TESTS=1 python3 -m pytest -q tests/test_docker_integration.py

# Backbone's build-time compatibility runner, read-only against a Backbone checkout
# (CROWSNEST_BACKBONE_REF, default ../Crows-Nest-Backbone).
certify:
	CROWSNEST_CERTIFY=1 python3 -m pytest -q tests/test_service_contract.py

VERSION = $(shell python3 -c "import tomllib; print(tomllib.load(open('pyproject.toml', 'rb'))['project']['version'])")

runtime-image:
	docker build -f docker/runtime.Dockerfile -t crowsnest-agent-runtime:$(VERSION) .

# Throughput and latency profile with a stub model (no network beyond localhost).
load-profile:
	python3 tools/load_profile.py --tasks 200 --workers 4
