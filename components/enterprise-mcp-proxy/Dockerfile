# Built from uv.lock, so the image runs the dependency versions the repository tests, and two
# builds of the same commit resolve the same way. Both uv and the base image are pinned for the
# same reason, by digest: a tag can be moved to another image, a digest names one. To take a newer
# base, resolve its digest (`docker buildx imagetools inspect python:3.12-slim`) and test the build.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

COPY --from=ghcr.io/astral-sh/uv:0.12.15@sha256:62f8c047d0a0e9ece6b53fc63df902585a67a47a7f318ddec4a37db586edc8e3 /uv /usr/local/bin/uv

LABEL org.opencontainers.image.title="enterprise-mcp-proxy" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PYTHON=/usr/local/bin/python \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app
# The whole workspace, because the lockfile covers every member and uv verifies it against them.
# Only the proxy is installed; `.dockerignore` keeps this to manifests and source.
COPY pyproject.toml uv.lock ./
COPY components/ components/
# The licence travels with the code it covers.
COPY LICENSE /usr/share/licenses/enterprise-mcp-proxy/LICENSE
RUN uv sync --no-build --locked --no-dev --package enterprise-mcp-proxy \
    && useradd --create-home --uid 10001 gateway

# The gateway keeps no state in the container: it is in PostgreSQL (MCP_DATABASE_URL), so any
# number of replicas can run from this image. `python -m proxy.admin migrate`, from the same image,
# brings the schema up to date before a new version starts.
ENV PATH=/app/.venv/bin:$PATH
USER gateway
EXPOSE 8000
# Each probe starts an interpreter, so after startup it runs every 30 s rather than every few;
# while starting, it probes every second so the container is reported healthy as soon as it is.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --start-interval=1s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]
# No `--timeout-graceful-shutdown`: a stop waits for requests in flight, because cancelling one
# cannot stop the thread on which a Linear call is running, and the shutdown would then close the
# store underneath it. The adapter's timeouts bound each step of a Linear call, not the whole of
# it; the platform's stop grace must outlast one (Compose sets 2 minutes), or a creation in flight
# is left `executing`.
CMD ["python", "-m", "uvicorn", "proxy.server:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
