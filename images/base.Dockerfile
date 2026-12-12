# One base image for every repo: buildpack-deps (Debian with compilers and the common -dev
# headers that sdists build against), uv, and the Pythons recipe.py picks from, uv-managed so no
# repo downloads an interpreter. The env layer adds the checkout and the installs on top.
#   docker build -f images/base.Dockerfile --build-context uv=docker-image://ghcr.io/astral-sh/uv:0.13.15 -t pw-base .
FROM buildpack-deps:trixie

COPY --from=uv /uv /uvx /usr/local/bin/
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_PYTHON_PREFERENCE=only-managed UV_LINK_MODE=copy \
    UV_TORCH_BACKEND=cpu UV_NO_PROGRESS=1
# A secret named `ca` is for local development behind a TLS-intercepting proxy; CI passes none.
RUN --mount=type=secret,id=ca,required=false \
    if [ -f /run/secrets/ca ]; then export SSL_CERT_FILE=/run/secrets/ca; fi; \
    uv python install 3.10 3.11 3.12 3.13 3.14 && chmod -R a+rX /opt/python

RUN useradd -m -u 1000 pw && mkdir -p /work /venv /cache && chown pw:pw /work /venv /cache
WORKDIR /work
