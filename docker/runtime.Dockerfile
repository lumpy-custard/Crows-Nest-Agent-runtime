# Runtime service image (Phase 6, ADR-42). Build from the repository root:
#   make runtime-image
# Runs as a non-root user. Configuration, agents, state and secrets are mounted
# at run time; nothing secret is baked into the image.
FROM python:3.13-slim AS build
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip wheel --no-cache-dir --wheel-dir /wheels .

# The static docker CLI only (no daemon), for the docker worker backend. It talks
# to a rootless daemon socket mounted by the operator; workers never see it (ADR-36).
FROM docker:27-cli AS dockercli

FROM python:3.13-slim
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
