# Base image for isolated task workers (ADR-36).
# The runtime starts it with a read-only root filesystem, no capabilities,
# no network and a non-root user; nothing here needs to run as root later.
# Pinned by digest (multi-arch index): a rebuild of the same release uses the same
# base. Update deliberately, in a reviewed release (docs/RELEASE.md).
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

RUN useradd --uid 65532 --user-group --no-create-home --shell /usr/sbin/nologin worker \
 && mkdir -p /workspace /out /shared \
 && chown worker:worker /workspace /out

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp

USER 65532:65532
WORKDIR /workspace
ENTRYPOINT ["sleep"]
CMD ["infinity"]
