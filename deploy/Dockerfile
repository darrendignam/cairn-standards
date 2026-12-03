# syntax=docker/dockerfile:1

# ---------- build stage: replicate upstream artifacts + render the static site ----------.
FROM python:3.12-slim-trixie AS builder
WORKDIR /work

# Hash-locked: a rebuild installs exactly the dependencies that were reviewed and tested, or
# fails. The project itself is installed without resolving anything further.
COPY pyproject.toml README.md requirements.lock ./
COPY src ./src
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
 && pip install --no-cache-dir --no-deps --no-build-isolation .

# Then bring in the registry and produce site/ + build/nginx/cairn-routes.conf.
COPY schemas ./schemas
COPY standards ./standards
# GITHUB_TOKEN can be passed as a build secret to lift GitHub API rate limits.
#
# `cairn all` rather than `cairn sync && cairn build`: the && chain stopped at the first
# non-zero, so a sync failure hid whether the render would also have failed, and it duplicated
# a composition cli.cmd_all already implements and tests.
#
# Any non-zero fails this RUN and discards the layer holding the seed snapshot. That is
# deliberate here and only here: this stage produces a release artifact, so an image missing a
# standard should not be published at all. The syncer loop makes the opposite call on the same
# codes, and does not use `cairn all` because it must tolerate build rc 3.
RUN --mount=type=secret,id=github_token,required=false \
    sh -c 'umask 022; export GITHUB_TOKEN="$(cat /run/secrets/github_token 2>/dev/null || true)"; \
           cairn validate && cairn all'

# ---------- runtime stage: a small nginx that seeds volumes and self-reloads ----------
FROM nginx:1.30-alpine AS runtime
# The volume mount points and the snapshot belong to the syncer's unprivileged user (uid 10001,
# created in deploy/Dockerfile.syncer), so whichever container mounts a fresh volume first, and
# whether or not it is seeded from here, the syncer can write to it. nginx only needs to read.
RUN rm -f /etc/nginx/conf.d/default.conf \
 && rm -rf /usr/share/nginx/html/* \
 && mkdir -p /etc/nginx/cairn \
 && chown 10001:10001 /usr/share/nginx/html /etc/nginx/cairn
COPY deploy/nginx.conf /etc/nginx/nginx.conf
COPY deploy/mime.types /etc/nginx/mime.types
COPY deploy/web-entrypoint.sh /usr/local/bin/web-entrypoint.sh
RUN chmod +x /usr/local/bin/web-entrypoint.sh

# Image-baked snapshot: seeds empty volumes on first boot so the site works before the
# syncer's first run. The syncer later overwrites these with freshly-replicated content.
COPY --from=builder --chown=10001:10001 /work/site/ /seed/
COPY --from=builder --chown=10001:10001 /work/build/nginx/ /seed-conf/

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD wget -qO- http://127.0.0.1:8080/healthz >/dev/null 2>&1 || exit 1

ENTRYPOINT ["/usr/local/bin/web-entrypoint.sh"]
