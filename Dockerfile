# Clams v2 — multi-stage: build the SPA with node, run on python slim.
FROM node:22-alpine AS web
WORKDIR /web
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# Node runtime for the evidence gate, copied (not apt-installed) so the gate
# ships the same node the agent container had — claudio-vscode #1 burned 18
# gate attempts on `npm: not found` (exit 127) because the gate image had
# python but no node. bookworm (glibc) matches python:3.12-slim's base, so
# the binaries run unmodified.
FROM node:22-bookworm AS nodebin

# docker CLI for the UI ops runner (#268): the CLI Runner screen runs
# `clamsctl status|monitor|logs` inside the api container, which talks to the
# daemon through the mounted socket (see the api service in
# docker-compose.yml). The compose *plugin* binary is fetched in the main
# stage below, pinned to the release this stack is developed against.
FROM docker:29-cli AS dockercli

# Go toolchain for the evidence gate, same invariant as node above: claudio
# is a Go repo, and #283's first plan had to drop `go build ./...` checks
# after the gate answered 127 — Go changes were then merged without ever
# being compiled. GOTOOLCHAIN=auto (the default) lets go fetch a newer
# toolchain itself if a repo's go.mod pins one; the runner has network.
FROM golang:1.24-bookworm AS gobin

FROM python:3.12-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl sqlite3 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
RUN mkdir -p /usr/local/lib/docker/cli-plugins \
    && case "$(dpkg --print-architecture)" in \
         arm64) a=aarch64 ;; *) a=x86_64 ;; esac \
    && curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-compose \
         "https://github.com/docker/compose/releases/download/v5.8.0/docker-compose-linux-$a" \
    && chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY migrations ./migrations
COPY config ./config
# server-rendered pages (improvements_ui.py looks for templates/ at the app
# root): without this copy the merged feature 500s inside the container even
# though it passed the gate and merged cleanly (clams#272 follow-through)
COPY templates ./templates
RUN pip install --no-cache-dir . \
    # evidence-gate run commands execute here: pytest plus claudio's own
    # backend/core deps (see claudio-backend|core/pyproject.toml) so the
    # suites the briefs run can import and collect, plus ruff because plans'
    # run: commands lint with it: the gate must ship the same tools the
    # agent had, or a plan verified in the agent container fails the gate
    # on environment instead of on the work
    && pip install --no-cache-dir pytest pytest-asyncio aiosqlite croniter ruff \
       "google-adk[openai]>=2.0,<3" mcp fastapi "uvicorn[standard]" pyyaml pypdf httpx
COPY --from=web /web/dist ./frontend/dist
COPY --from=nodebin /usr/local/bin/node /usr/local/bin/node
COPY --from=nodebin /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
COPY --from=gobin /usr/local/go /usr/local/go
RUN ln -sf /usr/local/go/bin/go /usr/local/bin/go \
    && ln -sf /usr/local/go/bin/gofmt /usr/local/bin/gofmt
# clamsctl resolves its compose file (and the .env compose needs) next to the
# script, so the ops runner's working set lives in /opt/clams-ops: the script
# and a fallback copy of the compose file ship in the image; the api service
# bind-mounts the live host compose file and .env over them so the in-image
# view never drifts from the running stack.
RUN mkdir -p /opt/clams-ops
COPY clamsctl docker-compose.yml /opt/clams-ops/
RUN chmod +x /opt/clams-ops/clamsctl \
    && ln -s /opt/clams-ops/clamsctl /usr/local/bin/clamsctl
ENTRYPOINT ["clams"]
CMD ["--help"]
