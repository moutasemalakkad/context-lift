#!/usr/bin/env bash
# Build the image and run one contextlift command as a SERVICE ACCOUNT.
#
#   deploy/cloud_run_job.sh build
#   deploy/cloud_run_job.sh run classes --spec examples/thelook/spec ...
#   deploy/cloud_run_job.sh run --workspace-gcs gs://BUCKET/ws classes ...
#   deploy/cloud_run_job.sh sync gs://BUCKET/ws ./local_ws
#
# Managed Workspace accounts can be refused by the Conversational Analytics API
# with `access_denied: Account restricted` when minting OAuth tokens, and org
# policies often disable downloaded service-account JSON keys.
#
#   the user account directly            Account restricted
#   a second project                     Account restricted (account, not project)
#   service-account impersonation        Account restricted (user identity still mints token)
#   re-authenticating OAuth credentials  Account restricted
#   a downloaded service-account key     org policy: enforced: true
#
# On Cloud Run the machine IS the service account. Its metadata server hands
# the process a token with no login, no key on disk and no human in the chain.
#
# It is also the shape a customer needs. A framework that runs only from one
# laptop with one person's credential cannot be handed to anybody, and a
# round that takes an hour should not die when a laptop sleeps.
set -euo pipefail

# Not `:?` here: running this with no arguments should print the help, not
# fail on a variable the reader has not been told about yet.
PROJECT="${CONTEXTLIFT_RUN_PROJECT:-}"
REGION="${CONTEXTLIFT_RUN_REGION:-us-central1}"
SA="${CONTEXTLIFT_RUN_SA:-}"
REPO="${CONTEXTLIFT_RUN_REPO:-contextlift}"
IMAGE_TAG="${CONTEXTLIFT_RUN_TAG:-latest}"
WORKSPACE_GCS="${CONTEXTLIFT_WORKSPACE_GCS:-}"
MEMORY="${CONTEXTLIFT_RUN_MEMORY:-2Gi}"
CPU="${CONTEXTLIFT_RUN_CPU:-2}"
TASK_TIMEOUT="${CONTEXTLIFT_RUN_TIMEOUT:-3600s}"
VPC_NETWORK="${CONTEXTLIFT_RUN_VPC_NETWORK:-}"
VPC_SUBNET="${CONTEXTLIFT_RUN_VPC_SUBNET:-}"
SECRETS="${CONTEXTLIFT_RUN_SECRETS:-}"

need() {
  [ -n "$PROJECT" ] || { echo "set CONTEXTLIFT_RUN_PROJECT" >&2; exit 2; }
  [ -n "$SA" ] || { echo "set CONTEXTLIFT_RUN_SA, e.g. runner@$PROJECT.iam.gserviceaccount.com" >&2; exit 2; }
}

need_project() {
  [ -n "$PROJECT" ] || { echo "set CONTEXTLIFT_RUN_PROJECT" >&2; exit 2; }
}

# Encode CLI arguments using gcloud's custom list delimiter (^DELIM^...) so
# comma-separated flags like `--datasets a,b` are never split on gcloud's
# default comma separator.
join_gcloud_args() {
  local delim=""
  local cand arg conflict
  for cand in "|" "~" "@" "#" "%"; do
    conflict=0
    for arg in "$@"; do
      if [[ "$arg" == *"$cand"* ]]; then
        conflict=1
        break
      fi
    done
    if [ "$conflict" -eq 0 ]; then
      delim="$cand"
      break
    fi
  done
  if [ -z "$delim" ]; then
    echo "cannot encode arguments containing all supported gcloud delimiters" >&2
    exit 2
  fi
  local joined=""
  local first=1
  for arg in "$@"; do
    if [ "$first" -eq 1 ]; then
      joined="$arg"
      first=0
    else
      joined="${joined}${delim}${arg}"
    fi
  done
  printf '^%s^%s' "$delim" "$joined"
}

IMAGE="$REGION-docker.pkg.dev/$PROJECT/$REPO/contextlift:$IMAGE_TAG"
JOB="${CONTEXTLIFT_RUN_JOB:-contextlift-job}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

case "${1:-}" in

build)  # Cloud Build, so no local Docker daemon is needed. Reads
        # .dockerignore, which excludes _personal/: customer data must
        # never be built into an image.
  need
  gcloud artifacts repositories describe "$REPO" \
      --location="$REGION" --project="$PROJECT" >/dev/null 2>&1 || \
    gcloud artifacts repositories create "$REPO" \
      --repository-format=docker --location="$REGION" --project="$PROJECT" \
      --description="contextlift evaluation images"
  gcloud builds submit "$HERE" --tag "$IMAGE" --project="$PROJECT"
  ;;

run)    # Everything after `run` (and optional `--workspace-gcs`) is the
        # contextlift command line. One image serves every verb, so this takes
        # the command rather than wrapping one of them.
  need
  shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --workspace-gcs)
        [ $# -ge 2 ] || { echo "--workspace-gcs requires a gs:// URI" >&2; exit 2; }
        WORKSPACE_GCS="$2"
        shift 2
        ;;
      --workspace-gcs=*)
        WORKSPACE_GCS="${1#*=}"
        shift
        ;;
      *)
        break
        ;;
    esac
  done
  [ $# -gt 0 ] || { echo "usage: $0 run [--workspace-gcs gs://bucket[/prefix]] <contextlift args...|script.py args...>" >&2; exit 2; }

  EXTRA_JOB_FLAGS=()
  ENV_VARS="PYTHONUNBUFFERED=1"
  if [ -n "$WORKSPACE_GCS" ]; then
    case "$WORKSPACE_GCS" in
      gs://*)
        ;;
      *)
        echo "invalid --workspace-gcs URI '$WORKSPACE_GCS': must start with gs://" >&2
        exit 2
        ;;
    esac
    GCS_REST="${WORKSPACE_GCS#gs://}"
    GCS_BUCKET="${GCS_REST%%/*}"
    if [ -z "$GCS_BUCKET" ]; then
      echo "invalid --workspace-gcs URI '$WORKSPACE_GCS': missing bucket name" >&2
      exit 2
    fi
    if [[ "$GCS_REST" == */* ]]; then
      GCS_PREFIX="${GCS_REST#*/}"
      GCS_PREFIX="${GCS_PREFIX#/}"
      GCS_PREFIX="${GCS_PREFIX%/}"
    else
      GCS_PREFIX=""
    fi
    if [ -n "$GCS_PREFIX" ]; then
      WS_MOUNT="/workspace/$GCS_PREFIX"
    else
      WS_MOUNT="/workspace"
    fi
    ENV_VARS="${ENV_VARS},CONTEXTLIFT_WORKSPACE=${WS_MOUNT},CONTEXTLIFT_WORKSPACE_GCS=${WORKSPACE_GCS}"
    EXTRA_JOB_FLAGS+=(
      "--add-volume=name=workspace,type=cloud-storage,bucket=${GCS_BUCKET}"
      "--add-volume-mount=volume=workspace,mount-path=/workspace"
    )
  fi

  if [ -n "$VPC_NETWORK" ]; then
    EXTRA_JOB_FLAGS+=("--network=${VPC_NETWORK}")
    if [ -n "$VPC_SUBNET" ]; then
      EXTRA_JOB_FLAGS+=("--subnet=${VPC_SUBNET}")
    fi
  fi
  if [ -n "$SECRETS" ]; then
    EXTRA_JOB_FLAGS+=("--set-secrets=${SECRETS}")
  fi

  # A stage under scripts/ is as much a part of this pipeline as a CLI verb,
  # and several of them are the only way to run a step (spec_schema,
  # attribute_committed, regate_literals). So one job serves both: a first
  # argument ending in .py runs under python, anything else is a contextlift verb.
  case "$1" in
    *.py) CMD=python ;;
    *)    CMD=contextlift ;;
  esac
  ENCODED_ARGS="$(join_gcloud_args "$@")"
  gcloud run jobs describe "$JOB" --region="$REGION" --project="$PROJECT" \
      >/dev/null 2>&1 && VERB=update || VERB=create
  if [ "$VERB" = "update" ] && [ -z "$WORKSPACE_GCS" ]; then
    EXTRA_JOB_FLAGS+=("--clear-volume-mounts" "--clear-volumes")
  fi
  gcloud run jobs "$VERB" "$JOB" \
      --image="$IMAGE" --region="$REGION" --project="$PROJECT" \
      --service-account="$SA" \
      --task-timeout="$TASK_TIMEOUT" --max-retries=0 --memory="$MEMORY" --cpu="$CPU" \
      --set-env-vars="$ENV_VARS" \
      ${EXTRA_JOB_FLAGS[@]+"${EXTRA_JOB_FLAGS[@]}"} \
      --command="$CMD" --args="$ENCODED_ARGS"
  gcloud run jobs execute "$JOB" --region="$REGION" --project="$PROJECT" --wait
  ;;

sync)   # Sync a workspace directory between local disk and Cloud Storage.
  shift
  [ $# -eq 2 ] || { echo "usage: $0 sync <src> <dst>" >&2; exit 2; }
  gcloud storage rsync -r "$1" "$2"
  ;;

logs)
  need_project
  LOG_LIMIT="${2:-80}"
  if ! [[ "$LOG_LIMIT" =~ ^[0-9]+$ ]] || [ "$LOG_LIMIT" -lt 1 ]; then
    echo "invalid log limit '$LOG_LIMIT': must be a positive integer" >&2
    exit 2
  fi
  gcloud logging read \
    "resource.type=cloud_run_job AND resource.labels.job_name=$JOB" \
    --project="$PROJECT" --limit="$LOG_LIMIT" --format='value(textPayload)'
  ;;

whoami) # Prove the job runs as the SA and not as a person. This is the whole
        # point of the exercise, so it gets its own verb.
  need_project
  echo "would run as: $SA"
  gcloud run jobs describe "$JOB" --region="$REGION" --project="$PROJECT" \
      --format='value(template.template.serviceAccount)' 2>/dev/null \
    || echo "  (job not created yet)"
  ;;

*)
  # Every leading comment line, so the header cannot drift out of
  # range when the code above it moves.
  awk 'NR>1 && /^#/ {sub(/^# ?/,""); print; next} NR>1 {exit}' \
      "${BASH_SOURCE[0]}"
  echo
  echo "verbs: build | run [--workspace-gcs gs://...] <args...> | sync <src> <dst> | logs [n] | whoami"
  echo
  echo "  CONTEXTLIFT_RUN_PROJECT    required"
  echo "  CONTEXTLIFT_RUN_SA         required"
  echo "  CONTEXTLIFT_RUN_REGION     default us-central1"
  echo "  CONTEXTLIFT_RUN_REPO       default contextlift"
  echo "  CONTEXTLIFT_RUN_JOB        default contextlift-job"
  echo "  CONTEXTLIFT_WORKSPACE_GCS  optional gs://bucket[/prefix] mounted at /workspace"
  ;;
esac
