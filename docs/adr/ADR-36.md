# ADR-36: Container backend for isolated workers

**Date:** 2026-12-02

**Status:** Proposed; resolves the "container backend" open decision in BUILD-PLAN.md.

## Context
ADR-17 requires short-lived isolated workers; ARCHITECTURE.md requires filesystem, network and resource isolation and denies host socket and credential mounts. Existing Crows Nest infrastructure (Ansible roles, Backbone, service Dockerfiles and compose files) uses Docker; Podman is not used anywhere. See [system context and glossary](../SYSTEM-CONTEXT.md).

## Decision
- Docker is the initial worker backend, behind an `ExecutionBackend` interface so Podman (Docker-compatible API) or another backend can replace it.
- Only the execution service talks to the Docker daemon. Workers never receive the Docker socket, and agents never issue container commands.
- Workers run hardened by default: non-root user, read-only root filesystem, all capabilities dropped, `no-new-privileges`, no network, CPU/memory/PID limits, a small `tmpfs` for `/tmp`, and only the task's own workspace directories mounted. These settings are not configurable by agents or tasks.
- Rootless Docker is recommended for pilot hardening (Phase 6).

## Consequences
One container engine across the platform. Access to the Docker socket is root-equivalent on a rootful host, so the execution service is a privileged component and must be treated as such. Network egress for workers is denied until an allowlisted egress design exists.

## Verification
`tests/test_execution.py` checks the generated `docker run` arguments and workspace containment; `tests/test_docker_integration.py` runs a real hardened worker when Docker and the worker image are available.
