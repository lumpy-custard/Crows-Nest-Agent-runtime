# Runtime service image (Phase 6, ADR-42). Build from the repository root:
#   make runtime-image
# Runs as a non-root user. Configuration, agents, state and secrets are mounted
# at run time; nothing secret is baked into the image.
# Bases are pinned by digest (multi-arch index): a rebuild of the same release
# uses the same bases. Update deliberately, in a reviewed release (docs/RELEASE.md).
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip wheel --no-cache-dir --wheel-dir /wheels .

# The static docker CLI only (no daemon), for the docker worker backend. It talks
# to a rootless daemon socket mounted by the operator; workers never see it (ADR-36).
FROM docker:27-cli@sha256:851f91d241214e7c6db86513b270d58776379aacc5eb9c4a87e5b47115e3065c AS dockercli

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir --no-index --find-links /wheels crowsnest-agent-runtime \
 && find /wheels -name '*.whl' -delete \
 && useradd --uid 10001 --user-group --create-home --shell /usr/sbin/nologin runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001:10001
WORKDIR /srv/agent-runtime
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8090/health',timeout=4).status==200 else 1)"]
ENTRYPOINT ["crowsnest-runtime"]
CMD ["serve", "-c", "/srv/agent-runtime/config/runtime.yaml", "--log-format", "json"]
