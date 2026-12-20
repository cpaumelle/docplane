# shellcheck shell=bash
# Shared PostgreSQL endpoint selection for the schema-catalogue host wrappers.
#
# Sourced (never executed) by run_schema_catalogue_reconciliation.sh and
# run_schema_catalogue_source_observer.sh after each has resolved exactly one
# source container from its Compose project/service labels. The caller must
# define fail(), which reports and exits 78; nothing here falls back.
#
# Selection contract:
#   - CATALOGUE_SOURCE_DOCKER_NETWORK unset/empty: the container must have
#     exactly one network with an address (the original single-address rule).
#   - CATALOGUE_SOURCE_DOCKER_NETWORK=<name>: the container must be attached to
#     exactly that network, exactly once, with one address; every other network
#     is ignored. The first or "any" address is never chosen.
#   - The address must parse as an IP address.
#   - sslmode=disable additionally requires the selected network to be the
#     allowlisted plaintext bridge for (CATALOGUE_ENVIRONMENT,
#     CATALOGUE_SOURCE_IDENTITY); keep that table in step with
#     _PLAINTEXT_BRIDGES in scripts/schema_catalogue_connection.py.
#
# On success it exports CATALOGUE_SOURCE_HOST and, for plaintext only,
# CATALOGUE_SOURCE_DOCKER_NETWORK_VERIFIED.

schema_catalogue_plaintext_bridge_network() {
  local environment="$1" identity="$2"
  case "$environment" in
    development) [[ "$identity" == "VM1124/trevarn" ]] && echo trevarn-net ;;
    production)  [[ "$identity" == "VPS3/trevarn" ]] && echo trevarn-net ;;
  esac
  return 0
}

# schema_catalogue_select_endpoint <container-id>
schema_catalogue_select_endpoint() {
  local container="$1" configured="${CATALOGUE_SOURCE_DOCKER_NETWORK:-}"
  local network_output row name address selected_network="" selected_address=""
  local matches=0
  local -a addressed=()

  if [[ -n "$configured" && ! "$configured" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
    fail "CATALOGUE_SOURCE_DOCKER_NETWORK is not a valid Docker network name"
  fi

  network_output="$(
    docker inspect --format '{{range $name, $network := .NetworkSettings.Networks}}{{printf "%s=%s\n" $name $network.IPAddress}}{{end}}' \
      "$container"
  )" || fail "PostgreSQL endpoint lookup failed"

  while IFS= read -r row; do
    [[ -n "$row" ]] || continue
    name="${row%%=*}"
    address="${row#*=}"
    if [[ -n "$configured" ]]; then
      [[ "$name" == "$configured" ]] || continue
      matches=$((matches + 1))
      selected_network="$name"
      selected_address="$address"
    elif [[ -n "$address" ]]; then
      addressed+=("$name=$address")
    fi
  done <<< "$network_output"

  if [[ -n "$configured" ]]; then
    (( matches == 1 )) \
      || fail "PostgreSQL endpoint did not resolve uniquely on configured network $configured"
    [[ -n "$selected_address" ]] \
      || fail "PostgreSQL endpoint did not resolve uniquely on configured network $configured"
  else
    (( ${#addressed[@]} == 1 )) \
      || fail "PostgreSQL endpoint did not resolve uniquely (set CATALOGUE_SOURCE_DOCKER_NETWORK for a multi-network container)"
    selected_network="${addressed[0]%%=*}"
    selected_address="${addressed[0]#*=}"
  fi

  python3 - "$selected_address" <<'PY' || fail "PostgreSQL endpoint validation failed"
import ipaddress
import sys
ipaddress.ip_address(sys.argv[1])
PY
  export CATALOGUE_SOURCE_HOST="$selected_address"

  # Plaintext (sslmode=disable) only on an unpublished, allowlisted Docker bridge,
  # and only when the address actually used is on that bridge.
  if [[ "${CATALOGUE_SOURCE_SSLMODE:-${PGSSLMODE:-}}" == "disable" ]]; then
    local expected_network
    expected_network="$(schema_catalogue_plaintext_bridge_network "${CATALOGUE_ENVIRONMENT:-}" "${CATALOGUE_SOURCE_IDENTITY:-}")"
    [[ -n "$expected_network" && "$selected_network" == "$expected_network" ]] \
      || fail "sslmode=disable is allowed only for an allowlisted Trevarn Docker bridge (VM1124 development, VPS3 production)"
    export CATALOGUE_SOURCE_DOCKER_NETWORK_VERIFIED="$expected_network"
  fi
}
