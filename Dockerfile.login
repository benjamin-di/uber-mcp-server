# syntax=docker/dockerfile:1.7
# uber-mcp-login: the browser a person signs in to Uber with (src/uber_login), built on
# mcp-login-base (pinned Google Chrome stable, Xvfb, x11vnc, noVNC, CJK fonts, Mesa/Vulkan,
# browser-node, uv). Never automates the sign-in (tests/test_login_safety.py).
FROM ghcr.io/benjamin-di/mcp-login-base:sha-5b4f09e8a9cb@sha256:a4c0dfd0ba95a35c3f6676e90460fe8c609bfa89ab543b833829ef6acd2f0060

USER 0

COPY runtime-installer.py /tmp/runtime-installer.py
RUN python /tmp/runtime-installer.py && rm /tmp/runtime-installer.py

ENV UBER_LOGIN_NOVNC=/opt/novnc

# Locked Patchright dependencies first, so signin-window and other Python login
# dependency updates reuse the cached Patchright driver layer.
COPY requirements-patchright.lock /tmp/requirements-patchright.lock
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_CACHE_DIR=/root/.cache/uv uv pip install --system --compile-bytecode --require-hashes -r /tmp/requirements-patchright.lock \
 && rm -f /tmp/requirements-patchright.lock

# Remaining locked login dependencies (including signin-window) and managed Chrome policy.
COPY requirements-login.lock /tmp/requirements-login.lock
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_CACHE_DIR=/root/.cache/uv uv pip install --system --compile-bytecode --require-hashes -r /tmp/requirements-login.lock \
 && python -m signin_window.browser install-policy \
 && rm -f /tmp/requirements-login.lock

WORKDIR /app
COPY pyproject.toml README.md LICENSE THIRD_PARTY_NOTICES ./
COPY src ./src
COPY scripts/embed-build-identity.py /tmp/embed-build-identity.py
ARG VERSION
ARG VCS_REF
RUN python /tmp/embed-build-identity.py "$VERSION" "$VCS_REF"
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_CACHE_DIR=/root/.cache/uv uv pip install --system --compile-bytecode --no-deps . && rm -rf /app/src

RUN python -c "from pathlib import Path; import patchright; p = Path(patchright.__file__).parent / 'driver' / 'node'; p.unlink(missing_ok=True); p.symlink_to('/usr/local/bin/browser-node')" \
 && python -m patchright --version

ARG BUILD_DATE=unknown
ARG SOURCE_URL=https://github.com/benjamin-di/uber-mcp-server
LABEL org.opencontainers.image.title="uber-mcp-login" \
      org.opencontainers.image.description="The browser a person signs in to Uber with, for uber-mcp on a server" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.source="${SOURCE_URL}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.created="${BUILD_DATE}"

EXPOSE 8080
USER 1000:1000
ENTRYPOINT ["dumb-init", "--"]
CMD ["python", "-m", "uber_login"]
