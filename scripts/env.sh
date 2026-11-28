#!/usr/bin/env bash
# Loads project environment variables from .env (or current shell), writes
# defaulted and derived values back into a managed section of .env, and renders
# parameterized Kubernetes and GCP manifests into .rendered/manifests/.
#
# Usage:
#   source scripts/env.sh

if [ -n "${BASH_SOURCE[0]:-}" ]; then
  _agw_self="${BASH_SOURCE[0]}"
elif [ -n "${ZSH_VERSION:-}" ]; then
  eval '_agw_self="${(%):-%x}"'
else
  _agw_self="$0"
fi
REPO_ROOT="$(cd "$(dirname "${_agw_self}")/.." && pwd)"
unset _agw_self

_agw_env_file="${REPO_ROOT}/.env"
_agw_env_marker="# --- Derived by scripts/env.sh (managed automatically; do not edit below) ---"
_agw_user_env_tmp=""
_agw_new_env_tmp=""

_agw_cleanup() {
  if [ -n "${_agw_user_env_tmp:-}" ]; then
    rm -f "${_agw_user_env_tmp}"
  fi
  if [ -n "${_agw_new_env_tmp:-}" ]; then
    rm -f "${_agw_new_env_tmp}"
  fi
  unset _agw_env_file _agw_env_marker _agw_user_env_tmp _agw_new_env_tmp \
    _agw_tmp_base _agw_var _agw_allexport_was_on _agw_src_rc \
    _agw_err _agw_val _agw_escaped
  unset -f _agw_read_var _agw_set_var _agw_export_var _agw_reset_tracked \
    _agw_env_has_key _agw_derive_var _agw_escape_dq _agw_render_file \
    _agw_render_manifests 2>/dev/null || true
}

_agw_read_var() {
  eval "printf '%s' \"\${$1:-}\""
}

_agw_set_var() {
  eval "$1=\"\$2\""
}

_agw_export_var() {
  eval "export $1=\"\$2\""
}

_agw_reset_tracked() {
  local _agw_name="$1"
  local _agw_prefix="$2"
  local _agw_flag=""
  local _agw_prev=""
  local _agw_cur=""
  _agw_flag="$(_agw_read_var "${_agw_prefix}${_agw_name}")"
  if [ "${_agw_flag}" = "1" ]; then
    _agw_prev="$(_agw_read_var "${_agw_prefix}VAL_${_agw_name}")"
    _agw_cur="$(_agw_read_var "${_agw_name}")"
    if [ "${_agw_cur}" = "${_agw_prev}" ]; then
      unset "${_agw_name}"
    fi
  fi
  unset "${_agw_prefix}${_agw_name}" "${_agw_prefix}VAL_${_agw_name}"
}

_agw_env_has_key() {
  local _agw_name="$1"
  [ -n "${_agw_user_env_tmp}" ] && \
    grep -Eq "^[[:space:]]*(export[[:space:]]+)?${_agw_name}=" "${_agw_user_env_tmp}"
}

_agw_derive_var() {
  local _agw_name="$1"
  local _agw_default="$2"
  local _agw_cur=""
  _agw_cur="$(_agw_read_var "${_agw_name}")"
  if [ -z "${_agw_cur}" ]; then
    _agw_export_var "${_agw_name}" "${_agw_default}"
    _agw_set_var "_AGW_MANAGED_${_agw_name}" "1"
    _agw_set_var "_AGW_MANAGED_VAL_${_agw_name}" "${_agw_default}"
  else
    _agw_export_var "${_agw_name}" "${_agw_cur}"
    if [ -f "${_agw_env_file}" ] && _agw_env_has_key "${_agw_name}"; then
      _agw_set_var "_AGW_DOTENV_${_agw_name}" "1"
      _agw_set_var "_AGW_DOTENV_VAL_${_agw_name}" "${_agw_cur}"
    fi
  fi
}

_agw_escape_dq() {
  printf '%s\n' "$1" | awk '{
    gsub(/\\/, "\\\\")
    gsub(/"/, "\\\"")
    gsub(/\$/, "\\$")
    gsub(/\140/, "\\\140")
    printf "%s", $0
  }'
}

_agw_render_file() {
  local _agw_src_file="$1"
  local _agw_dst_file="$2"
  sed \
    -e "s|\${PROJECT_ID}|${PROJECT_ID}|g" \
    -e "s|\${PROJECT_NUMBER}|${PROJECT_NUMBER}|g" \
    -e "s|\${ORG_ID}|${ORG_ID}|g" \
    -e "s|\${REGION}|${REGION}|g" \
    -e "s|\${CLUSTER_NAME}|${CLUSTER_NAME}|g" \
    -e "s|\${SERVICES_CIDR}|${SERVICES_CIDR}|g" \
    -e "s|\${AR_REPO}|${AR_REPO}|g" \
    -e "s|\${IMAGE_TAG}|${IMAGE_TAG}|g" \
    -e "s|\${ORDERS_MCP_HOST}|${ORDERS_MCP_HOST}|g" \
    -e "s|\${SHIPPING_AGENT_HOST}|${SHIPPING_AGENT_HOST}|g" \
    -e "s|\${UNREGISTERED_SVC_HOST}|${UNREGISTERED_SVC_HOST}|g" \
    -e "s|\${ORDERS_MCP_URL}|${ORDERS_MCP_URL}|g" \
    -e "s|\${SHIPPING_AGENT_URL}|${SHIPPING_AGENT_URL}|g" \
    -e "s|\${UNREGISTERED_SVC_URL}|${UNREGISTERED_SVC_URL}|g" \
    "${_agw_src_file}" > "${_agw_dst_file}"
}

_agw_render_manifests() {
  local _agw_src=""
  if [ -n "${ZSH_VERSION:-}" ]; then
    eval 'setopt local_options null_glob'
  fi
  mkdir -p "${RENDERED_DIR}/gcp"
  for _agw_src in "${REPO_ROOT}"/manifests/*.yaml; do
    [ -f "${_agw_src}" ] || continue
    _agw_render_file "${_agw_src}" "${RENDERED_DIR}/$(basename "${_agw_src}")"
  done
  for _agw_src in "${REPO_ROOT}"/manifests/gcp/*; do
    [ -f "${_agw_src}" ] || continue
    _agw_render_file "${_agw_src}" "${RENDERED_DIR}/gcp/$(basename "${_agw_src}")"
  done
  if [ -f "${REPO_ROOT}/certs/swp-ca.pem" ]; then
    {
      printf 'trustStores:\n- trustAnchors:\n  - pemCertificate: |\n'
      sed 's/^/      /' "${REPO_ROOT}/certs/swp-ca.pem"
    } > "${RENDERED_DIR}/gcp/trust-config.yaml"
  fi
}

# Reset variables previously populated by scripts/env.sh so re-sourcing in the
# same shell recomputes derived values cleanly without masking caller overrides.
for _agw_var in \
  PROJECT_ID PROJECT_NUMBER ORG_ID \
  REGION CLUSTER_NAME KUBE_CONTEXT SERVICES_CIDR AR_REPO IMAGE_TAG \
  ORDERS_MCP_HOST SHIPPING_AGENT_HOST UNREGISTERED_SVC_HOST \
  ORDERS_MCP_URL SHIPPING_AGENT_URL UNREGISTERED_SVC_URL \
  RENDERED_DIR; do
  _agw_reset_tracked "${_agw_var}" "_AGW_MANAGED_"
  _agw_reset_tracked "${_agw_var}" "_AGW_DOTENV_"
done

if [ -f "${_agw_env_file}" ]; then
  _agw_tmp_base="${TMPDIR:-/tmp}"
  case "${_agw_tmp_base}" in
    /) ;;
    */) _agw_tmp_base="${_agw_tmp_base%/}" ;;
  esac
  _agw_user_env_tmp="$(mktemp "${_agw_tmp_base}/agw-env-user.XXXXXX")"
  awk -v marker="${_agw_env_marker}" '
    $0 == marker { exit }
    /^[[:space:]]*$/ { blank = blank $0 "\n"; next }
    { printf "%s%s\n", blank, $0; blank = "" }
  ' "${_agw_env_file}" > "${_agw_user_env_tmp}"

  _agw_allexport_was_on=0
  case "$-" in
    *a*) _agw_allexport_was_on=1 ;;
  esac
  set -a
  # shellcheck disable=SC1090
  source "${_agw_user_env_tmp}"
  _agw_src_rc=$?
  if [ "${_agw_allexport_was_on}" -eq 0 ]; then
    set +a
  fi
  if [ "${_agw_src_rc}" -ne 0 ]; then
    _agw_cleanup
    unset -f _agw_cleanup
    # shellcheck disable=SC2317
    return 1 2>/dev/null || exit 1
  fi
fi

_agw_err=""
if [ -z "${PROJECT_ID:-}" ] || [ "${PROJECT_ID}" = "your-project-id" ]; then
  _agw_err="PROJECT_ID"
elif [ -z "${PROJECT_NUMBER:-}" ] || [ "${PROJECT_NUMBER}" = "123456789012" ]; then
  _agw_err="PROJECT_NUMBER"
elif [ -z "${ORG_ID:-}" ] || [ "${ORG_ID}" = "987654321098" ]; then
  _agw_err="ORG_ID"
fi

if [ -n "${_agw_err}" ]; then
  echo "ERROR: ${_agw_err} is not set. Copy .env.example to .env and set ${_agw_err}." >&2
  _agw_cleanup
  unset -f _agw_cleanup
  # shellcheck disable=SC2317
  return 1 2>/dev/null || exit 1
fi

export REPO_ROOT
for _agw_var in PROJECT_ID PROJECT_NUMBER ORG_ID; do
  _agw_val="$(_agw_read_var "${_agw_var}")"
  _agw_export_var "${_agw_var}" "${_agw_val}"
  if [ -f "${_agw_env_file}" ] && _agw_env_has_key "${_agw_var}"; then
    _agw_set_var "_AGW_DOTENV_${_agw_var}" "1"
    _agw_set_var "_AGW_DOTENV_VAL_${_agw_var}" "${_agw_val}"
  fi
done

_agw_derive_var REGION "us-central1"
_agw_derive_var CLUSTER_NAME "agw-gke-demo"
_agw_derive_var KUBE_CONTEXT "gke_${PROJECT_ID}_${REGION}_${CLUSTER_NAME}"
_agw_derive_var SERVICES_CIDR "34.118.224.0/20"
_agw_derive_var AR_REPO "agw-demo"
_agw_derive_var IMAGE_TAG "v1"
_agw_derive_var ORDERS_MCP_HOST "agw-orders-mcp-${PROJECT_NUMBER}.${REGION}.run.app"
_agw_derive_var SHIPPING_AGENT_HOST "agw-shipping-agent-${PROJECT_NUMBER}.${REGION}.run.app"
_agw_derive_var UNREGISTERED_SVC_HOST "agw-unregistered-svc-${PROJECT_NUMBER}.${REGION}.run.app"
_agw_derive_var ORDERS_MCP_URL "https://${ORDERS_MCP_HOST}/"
_agw_derive_var SHIPPING_AGENT_URL "https://${SHIPPING_AGENT_HOST}"
_agw_derive_var UNREGISTERED_SVC_URL "https://${UNREGISTERED_SVC_HOST}/"
_agw_derive_var RENDERED_DIR "${REPO_ROOT}/.rendered/manifests"

if [ -f "${_agw_env_file}" ]; then
  _agw_new_env_tmp="$(mktemp "${REPO_ROOT}/.env.tmp.XXXXXX")"
  {
    if [ -s "${_agw_user_env_tmp}" ]; then
      cat "${_agw_user_env_tmp}"
      printf '\n'
    fi
    printf '%s\n' "${_agw_env_marker}"
    for _agw_var in \
      REGION CLUSTER_NAME KUBE_CONTEXT SERVICES_CIDR AR_REPO IMAGE_TAG \
      ORDERS_MCP_HOST SHIPPING_AGENT_HOST UNREGISTERED_SVC_HOST \
      ORDERS_MCP_URL SHIPPING_AGENT_URL UNREGISTERED_SVC_URL \
      RENDERED_DIR; do
      if _agw_env_has_key "${_agw_var}"; then
        continue
      fi
      _agw_val="$(_agw_read_var "${_agw_var}")"
      _agw_escaped="$(_agw_escape_dq "${_agw_val}")"
      printf '%s="%s"\n' "${_agw_var}" "${_agw_escaped}"
    done
  } > "${_agw_new_env_tmp}"

  if cmp -s "${_agw_new_env_tmp}" "${_agw_env_file}"; then
    rm -f "${_agw_new_env_tmp}"
  else
    mv -f "${_agw_new_env_tmp}" "${_agw_env_file}"
  fi
  _agw_new_env_tmp=""
fi

_agw_render_manifests

_agw_cleanup
unset -f _agw_cleanup
