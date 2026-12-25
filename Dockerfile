# Run a round as a SERVICE ACCOUNT, not as a person.
#
# Managed Google Workspace accounts may be refused by the Conversational
# Analytics API with `access_denied: Account restricted` when minting OAuth
# tokens, and org policies often disable downloaded service-account keys
# (`iam.disableServiceAccountKeyCreation`: `enforced: true`).
#
# On Cloud Run the machine IS the service account. Its metadata server hands
# the process a token with no login, no key on disk and no human identity in
# the chain. That is how a batch job is supposed to authenticate.
#
# It is also the shape a team needs anyway: a framework that only runs from
# one laptop with one person's credential cannot be handed to anybody.
ARG PYTHON_IMAGE=python:3.12.8-slim-bookworm
FROM ${PYTHON_IMAGE}

ARG EXTRAS=bigquery,ca,catalog,yaml,gemini,lookml,duckdb,postgres,snowflake,databricks

LABEL org.opencontainers.image.title="contextlift" \
      org.opencontainers.image.description="Context CI for AI SQL agents, semantic layers, and enterprise warehouses" \
      org.opencontainers.image.source="https://github.com/moutasemalakkad/context-lift" \
      org.opencontainers.image.licenses="Apache-2.0"

# Cloud and warehouse extras only. The core is stdlib, and `dev` belongs in CI
# rather than in an image that runs paid rounds.
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Pin installer and build backend for reproducible builds without pulling
# unpinned build-isolation tooling at build time.
RUN pip install --no-cache-dir --upgrade pip==25.0.1 hatchling==1.27.0

# Copy build metadata, licenses, hatchling README metadata hook (`scripts/`),
# and sources BEFORE `pip install` so the custom metadata hook executes cleanly.
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY scripts/ ./scripts/
COPY src/ ./src/
RUN pip install --no-cache-dir --no-build-isolation \
    ".[$EXTRAS]"

# Run as a dedicated non-root user with a writable /workspace mount point for
# local runs and Cloud Storage volume mounts.
RUN groupadd --system --gid 10001 contextlift \
    && useradd --system --uid 10001 --gid contextlift \
       --home-dir /home/contextlift --create-home --shell /usr/sbin/nologin contextlift \
    && mkdir -p /workspace \
    && chown -R contextlift:contextlift /app /workspace

USER contextlift

# Verify the installed CLI entry point executes cleanly as the non-root user.
RUN contextlift --help >/dev/null

# No ENTRYPOINT of its own: a Cloud Run job passes the whole command, so one
# image serves `round`, `classes`, `mine` and the free readers. Running the
# image with no arguments prints the verb list cleanly and exits 0.
CMD ["contextlift", "--help"]
