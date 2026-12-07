# Cybernet Command orchestrator
FROM python:3.13-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
	PYTHONUNBUFFERED=1 \
	PIP_NO_CACHE_DIR=1 \
	PIP_DISABLE_PIP_VERSION_CHECK=1 \
	CYBERNET_DATA_DIR=/data \
	CYBERNET_PORT=8800

# git: the Obsidian vault is worked on through its own clone.
# iputils-ping: presence detection pings phones on the LAN. Unprivileged ICMP works because Docker sets
# net.ipv4.ping_group_range for each container (not under rootless or userns-remap).
RUN apt-get update \
	&& apt-get install -y --no-install-recommends git ca-certificates curl iputils-ping \
	&& rm -rf /var/lib/apt/lists/* \
	&& useradd --create-home --uid 1000 cybernet \
	&& mkdir -p /data && chown cybernet:cybernet /data

# Overnight cameras: YOLOX-nano (Apache-2.0) for cameras without on-board AI. Pinned by hash.
ARG YOLOX_URL=https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_nano.onnx
ARG YOLOX_SHA256=c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d
RUN mkdir -p /opt/models \
	&& curl -fsSL -o /opt/models/yolox_nano.onnx "$YOLOX_URL" \
	&& echo "$YOLOX_SHA256  /opt/models/yolox_nano.onnx" | sha256sum -c -

WORKDIR /app
# Install exactly what uv.lock pins (the versions the tests ran against), checked against
# the lockfile's hashes, then the app itself with --no-deps. A bare `pip install .` takes
# the newest of everything at build time, which once pulled in a FastAPI release that
# made every request fail. Upgrades arrive through uv.lock, tested and on purpose.
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv export --frozen --no-dev --no-emit-project -o /tmp/requirements.txt \
	&& pip install --require-hashes --no-deps -r /tmp/requirements.txt \
	&& pip install --no-deps . \
	&& rm -f /tmp/requirements.txt /usr/local/bin/uv

USER cybernet
VOLUME ["/data"]
EXPOSE 8800
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
	CMD curl -fsS http://127.0.0.1:8800/health || exit 1
CMD ["cybernet"]
