.PHONY: test lint worker-image test-docker certify

test:
	python3 -m pytest -q

lint:
	ruff check src tests && ruff format --check src tests

worker-image:
	docker build -f docker/worker.Dockerfile -t crowsnest-runtime-worker:latest docker

test-docker: worker-image
	CROWSNEST_DOCKER_TESTS=1 python3 -m pytest -q tests/test_docker_integration.py

# Backbone's build-time compatibility runner, read-only against a Backbone checkout
# (CROWSNEST_BACKBONE_REF, default ../Crows-Nest-Backbone).
certify:
	CROWSNEST_CERTIFY=1 python3 -m pytest -q tests/test_service_contract.py
