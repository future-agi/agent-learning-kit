FROM ghcr.io/astral-sh/uv:latest AS uvbin
FROM ubuntu:24.04

ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        python3.12 \
        python3.12-venv \
        uidmap \
    && rm -rf /var/lib/apt/lists/* \
    && command -v unshare \
    && command -v setpriv \
    && command -v mount \
    && command -v newuidmap \
    && command -v newgidmap

COPY --from=uvbin /uv /usr/local/bin/uv

RUN python3.12 -m venv /opt/alk-venv \
    && (grep -v '^root:' /etc/subuid > /tmp/subuid || true) && mv /tmp/subuid /etc/subuid \
    && (grep -v '^root:' /etc/subgid > /tmp/subgid || true) && mv /tmp/subgid /etc/subgid \
    && printf 'root:165536:65536\n' >> /etc/subuid \
    && printf 'root:165536:65536\n' >> /etc/subgid \
    && install -d -o root -g root -m 0755 /work /opt/alk

WORKDIR /opt/alk-build
COPY pyproject.toml README.md uv.lock ./

RUN export UV_LINK_MODE=copy \
    && uv export --frozen --no-emit-project --output-file /tmp/alk-requirements.txt \
    && uv pip install --python /opt/alk-venv/bin/python -r /tmp/alk-requirements.txt \
    && rm -rf /tmp/alk-requirements.txt /root/.cache/uv /opt/alk-build \
    && chmod -R a+rX,a-w /opt/alk-venv

ENV PATH="/opt/alk-venv/bin:/usr/bin:/bin" \
    PYTHONDONTWRITEBYTECODE=1 \
    ALK_HANDLER_ISOLATION=namespace

WORKDIR /work
