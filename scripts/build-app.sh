#!/usr/bin/env bash
# Builds and pushes the orders-mcp, shipping-agent, and support-agent container
# images from apps/<app>/ using Cloud Build and apps/<app>/cloudbuild.yaml.
#
# Usage:
#   ./scripts/build-app.sh [TAG] [--app=<orders-mcp|shipping-agent|support-agent>] [--deploy]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/env.sh"

SELECTED_APP="${APP:-}"
DEPLOY_MODE="${DEPLOY:-false}"
TAG_ARG=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --app=*)
      SELECTED_APP="${1#*=}"
      shift
      ;;
    --app)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --app requires a value (orders-mcp, shipping-agent, or support-agent)." >&2
        exit 1
      fi
      SELECTED_APP="$2"
      shift 2
      ;;
    --deploy)
      DEPLOY_MODE="true"
      shift
      ;;
    -h|--help)
      echo "Usage: $0 [TAG] [--app=<orders-mcp|shipping-agent|support-agent>] [--deploy]"
      exit 0
      ;;
    -*)
      echo "ERROR: Unknown option: $1" >&2
      exit 1
      ;;
    *)
      if [[ -z "${TAG_ARG}" ]]; then
        TAG_ARG="$1"
      else
        echo "ERROR: Unexpected positional argument: $1" >&2
        exit 1
      fi
      shift
      ;;
  esac
done

TAG="${TAG_ARG:-${IMAGE_TAG}}"
NAMESPACE="agents"

if [[ -z "${SELECTED_APP}" ]]; then
  APPS=("orders-mcp" "shipping-agent" "support-agent")
else
  case "${SELECTED_APP}" in
    orders-mcp|shipping-agent|support-agent)
      APPS=("${SELECTED_APP}")
      ;;
    *)
      echo "ERROR: Invalid app '${SELECTED_APP}'. Choose orders-mcp, shipping-agent, or support-agent." >&2
      exit 1
      ;;
  esac
fi

for app in "${APPS[@]}"; do
  echo "Submitting ${REPO_ROOT}/apps/${app} to Cloud Build (image=${app}:${TAG}, project=${PROJECT_ID})..."
  gcloud builds submit "${REPO_ROOT}/apps/${app}" \
    --config="${REPO_ROOT}/apps/${app}/cloudbuild.yaml" \
    --project="${PROJECT_ID}" \
    --substitutions="_REGION=${REGION},_REPOSITORY=${AR_REPO},_IMAGE_NAME=${app},_TAG=${TAG}"
done

if [[ "${DEPLOY_MODE}" == "true" ]]; then
  if [[ "${TAG}" != "${IMAGE_TAG}" ]]; then
    # Re-render manifests with the requested TAG before applying 01-agent.yaml.
    # shellcheck disable=SC1091
    IMAGE_TAG="${TAG}" source "${SCRIPT_DIR}/env.sh"
  fi
  echo "Applying rendered workloads manifest and restarting orders-mcp and support-agent in namespace ${NAMESPACE}..."
  kubectl --context="${KUBE_CONTEXT}" apply -f "${RENDERED_DIR}/01-agent.yaml"
  kubectl --context="${KUBE_CONTEXT}" -n "${NAMESPACE}" rollout restart deploy/orders-mcp deploy/support-agent
  kubectl --context="${KUBE_CONTEXT}" -n "${NAMESPACE}" rollout status deploy/orders-mcp --timeout=120s
  kubectl --context="${KUBE_CONTEXT}" -n "${NAMESPACE}" rollout status deploy/support-agent --timeout=120s
fi
