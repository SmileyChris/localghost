#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PROXY_COMPOSE_FILE=${PROXY_COMPOSE_FILE:-"${ROOT_DIR}/compose.yaml"}
PACKAGED_PROXY_COMPOSE_FILE="${ROOT_DIR}/src/localghost/proxy_compose.yaml"
PROXY_HTTPS_COMPOSE_FILE="${ROOT_DIR}/src/localghost/proxy_compose_https.yaml"
EXAMPLE_COMPOSE_FILE="${ROOT_DIR}/examples/compose.yaml"
PROJECT_A=${TEST_PROJECT_A:-localghost-fixture-a}
PROJECT_B=${TEST_PROJECT_B:-localghost-fixture-b}
HOST_PROJECT=${TEST_HOST_PROJECT:-localghost-fixture-host}
DOCKERFILE_PROJECT=${TEST_DOCKERFILE_PROJECT:-localghost-fixture-dockerfile}
FORWARD_NAME=lg-forward-fixture
FORWARD_BRIDGE_PROJECT="localghost-forward-${FORWARD_NAME}"
DEFAULT_PORT=${TEST_DEFAULT_PORT:-80}
ALTERNATE_PORT=${TEST_ALTERNATE_PORT:-18080}
HOST_APP_PORT=${TEST_HOST_APP_PORT:-19090}
HTTPS_PORT=${TEST_HTTPS_PORT:-18443}
FORWARD_APP_PORT=${TEST_FORWARD_APP_PORT:-19091}
ACTIVE_PORT=${DEFAULT_PORT}
OWNS_RESOURCES=0
HOST_DIR=''
DOCKERFILE_DIR=''
HOST_SERVER_PID=''
HOST_RUN_PID=''
FORWARD_DIR=''
FORWARD_SERVER_PID=''
FORWARD_STARTED=0
PUBLIC_ROOT_FILE=''
GHOST_REGISTRY_FILE=''

log() {
  printf '\n==> %s\n' "$*"
}

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

proxy() {
  LOCALGHOST_HTTP_PORT="${ACTIVE_PORT}" \
    docker compose -f "${PROXY_COMPOSE_FILE}" "$@"
}

proxy_https() {
  LOCALGHOST_HTTP_PORT="${ACTIVE_PORT}" \
    LOCALGHOST_HTTPS_PORT="${HTTPS_PORT}" \
    docker compose -f "${PACKAGED_PROXY_COMPOSE_FILE}" \
    -f "${PROXY_HTTPS_COMPOSE_FILE}" "$@"
}

# The packaged files don't hold the plugins: localghost adds them as it starts a
# service, so this does too.
proxy_https_with_plugins() {
  local service=$1
  shift
  uv run --frozen --project "${ROOT_DIR}" python -c '
import sys
from pathlib import Path

from localghost.hub_plugins import compose_file

print(compose_file(Path(sys.argv[1]), sys.argv[2]))
' "${ROOT_DIR}/src/localghost/traefik_plugin" "${service}" \
    | proxy_https -f - "$@"
}

app() {
  local project=$1
  shift
  COMPOSE_PROJECT_NAME="${project}" \
    docker compose -f "${EXAMPLE_COMPOSE_FILE}" "$@"
}

host_bridge() {
  COMPOSE_PROJECT_NAME="${HOST_PROJECT}" \
    docker compose -f "${HOST_DIR}/compose.yaml" "$@"
}

dockerfile_app() {
  COMPOSE_PROJECT_NAME="${DOCKERFILE_PROJECT}" \
    docker compose -f "${DOCKERFILE_DIR}/compose.yaml" "$@"
}

# Deliberately not isolated like the host run above: the hub mounts
# "$(localghost_state_dir)/registry" read-only for ghost pages, so the forward
# must write to that same state dir for the ghost-page step to see its entry.
# Cleanup therefore forgets the entry as well as stopping the session.
forward_cli() {
  LOCALGHOST_HTTP_PORT="${ACTIVE_PORT}" \
    uv run --frozen --project "${ROOT_DIR}" localghost "$@"
}

start_forward_server() {
  (
    cd "${FORWARD_DIR}"
    exec python3 -m http.server "${FORWARD_APP_PORT}" --bind 127.0.0.1
  ) >>"${FORWARD_DIR}/server.log" 2>&1 &
  FORWARD_SERVER_PID=$!
}

stop_forward_server() {
  kill "${FORWARD_SERVER_PID}" >/dev/null 2>&1 || true
  wait "${FORWARD_SERVER_PID}" >/dev/null 2>&1 || true
  FORWARD_SERVER_PID=''
}

# Poll the forward's hostname for an HTTP status (and, optionally, a body
# fragment), since the route takes a second or two to come up or go down.
wait_for_forward_status() {
  local expected_status=$1
  local expected_body=${2:-}
  local attempt body status
  for attempt in $(seq 1 30); do
    body=$(curl --noproxy '*' --silent --max-time 2 \
      --header 'Accept: text/html' --header "Host: ${FORWARD_NAME}.localhost" \
      --write-out '\n%{http_code}' "http://127.0.0.1:${ACTIVE_PORT}/" 2>/dev/null || true)
    status=${body##*$'\n'}
    if [[ ${status} == "${expected_status}" && ${body} == *"${expected_body}"* ]]; then
      return 0
    fi
    sleep 1
  done
  fail "${FORWARD_NAME}.localhost did not return ${expected_status} containing '${expected_body}'"
}

cleanup() {
  local exit_code=$?
  trap - EXIT INT TERM
  # The foreground runner owns a bridge attached to the shared network. Stop
  # it before taking down the proxy so Compose can remove that network too.
  if [[ -n ${HOST_RUN_PID} ]]; then
    kill "${HOST_RUN_PID}" >/dev/null 2>&1 || true
    wait "${HOST_RUN_PID}" >/dev/null 2>&1 || true
  fi
  if [[ ${OWNS_RESOURCES} == 1 ]]; then
    if [[ -n ${HOST_DIR} && -f ${HOST_DIR}/compose.yaml ]]; then
      host_bridge down --remove-orphans --volumes >/dev/null 2>&1 || true
    fi
    if [[ -n ${DOCKERFILE_DIR} && -f ${DOCKERFILE_DIR}/compose.yaml ]]; then
      dockerfile_app down --remove-orphans --volumes >/dev/null 2>&1 || true
    fi
    if [[ ${FORWARD_STARTED} == 1 ]]; then
      forward_cli sessions stop "${FORWARD_NAME}" >/dev/null 2>&1 || true
      forward_cli sessions forget "${FORWARD_NAME}" >/dev/null 2>&1 || true
      forward_bridge_ids=$(docker ps -aq \
        --filter "label=com.docker.compose.project=${FORWARD_BRIDGE_PROJECT}" \
        2>/dev/null || true)
      if [[ -n ${forward_bridge_ids} ]]; then
        # shellcheck disable=SC2086
        docker rm -f ${forward_bridge_ids} >/dev/null 2>&1 || true
      fi
    fi
    app "${PROJECT_A}" down --remove-orphans --volumes >/dev/null 2>&1 || true
    app "${PROJECT_B}" down --remove-orphans --volumes >/dev/null 2>&1 || true
    if [[ -n ${PUBLIC_ROOT_FILE} ]]; then
      proxy_https down --remove-orphans --volumes >/dev/null 2>&1 || true
    else
      proxy down --remove-orphans --volumes >/dev/null 2>&1 || true
    fi
  fi
  if [[ -n ${HOST_SERVER_PID} ]]; then
    kill "${HOST_SERVER_PID}" >/dev/null 2>&1 || true
    wait "${HOST_SERVER_PID}" >/dev/null 2>&1 || true
  fi
  if [[ -n ${FORWARD_SERVER_PID} ]]; then
    kill "${FORWARD_SERVER_PID}" >/dev/null 2>&1 || true
    wait "${FORWARD_SERVER_PID}" >/dev/null 2>&1 || true
  fi
  if [[ -n ${FORWARD_DIR} ]]; then
    rm -rf "${FORWARD_DIR}"
  fi
  if [[ -n ${HOST_DIR} ]]; then
    rm -rf "${HOST_DIR}"
  fi
  if [[ -n ${DOCKERFILE_DIR} ]]; then
    rm -rf "${DOCKERFILE_DIR}"
  fi
  if [[ -n ${PUBLIC_ROOT_FILE} ]]; then
    rm -f "${PUBLIC_ROOT_FILE}"
  fi
  if [[ -n ${GHOST_REGISTRY_FILE} ]]; then
    rm -f "${GHOST_REGISTRY_FILE}"
  fi
  exit "${exit_code}"
}
trap cleanup EXIT INT TERM

assert_equal() {
  local expected=$1
  local actual=$2
  local description=$3
  [[ ${actual} == "${expected}" ]] || \
    fail "${description}: expected '${expected}', got '${actual}'"
}

wait_for_body() {
  local host=$1
  local expected=$2
  local body=''
  local attempt

  for attempt in $(seq 1 30); do
    body=$(curl --noproxy '*' --silent --show-error --max-time 2 \
      --header "Host: ${host}" "http://127.0.0.1:${ACTIVE_PORT}/" 2>/dev/null || true)
    if [[ ${body} == *"${expected}"* ]]; then
      printf '%s' "${body}"
      return 0
    fi
    sleep 1
  done

  fail "${host} did not return a response containing '${expected}'"
}

wait_for_https_body() {
  local host=$1
  local expected=$2
  local body=''
  local attempt

  for attempt in $(seq 1 30); do
    body=$(curl --noproxy '*' --silent --show-error --max-time 2 \
      --cacert "${PUBLIC_ROOT_FILE}" \
      --resolve "${host}:${HTTPS_PORT}:127.0.0.1" \
      "https://${host}:${HTTPS_PORT}/" 2>/dev/null || true)
    if [[ ${body} == *"${expected}"* ]]; then
      printf '%s' "${body}"
      return 0
    fi
    sleep 1
  done

  fail "${host} did not return a trusted HTTPS response containing '${expected}'"
}

wait_for_healthy_proxy() {
  local container_id
  local health
  local attempt
  container_id=$(proxy ps -q traefik)
  [[ -n ${container_id} ]] || fail 'Traefik container was not created'

  for attempt in $(seq 1 60); do
    health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' \
      "${container_id}")
    if [[ ${health} == healthy ]]; then
      return 0
    fi
    sleep 1
  done

  proxy logs traefik >&2 || true
  fail 'Traefik did not become healthy'
}

assert_loopback_publication() {
  local container_id=$1
  local expected_port=$2
  local publication
  publication=$(docker port "${container_id}" 80/tcp)
  assert_equal "127.0.0.1:${expected_port}" "${publication}" \
    'HTTP entrypoint publication'

  if docker port "${container_id}" 8080/tcp >/dev/null 2>&1; then
    fail 'Traefik raw API port 8080 must not be published'
  fi
}

command -v docker >/dev/null || fail 'docker is required'
command -v curl >/dev/null || fail 'curl is required'
command -v python3 >/dev/null || fail 'python3 is required'
command -v uv >/dev/null || fail 'uv is required'
docker compose version >/dev/null || fail 'Docker Compose is required'
docker info >/dev/null || fail 'A running Docker daemon is required'

# This suite tears the shared hub down with `--volumes`, which deletes the CA
# volumes along with everything else named `localghost`. That is fine on CI and
# on a fresh machine, but on a workstation with trusted HTTPS configured it
# leaves the hub unable to start until the root is bootstrapped again. Check
# this before the resource guards below, so the surprising consequence is the
# first thing reported rather than the second round trip.
localghost_state_dir() {
  if [[ -n ${LOCALGHOST_STATE_DIR:-} ]]; then
    printf '%s\n' "${LOCALGHOST_STATE_DIR}"
  else
    printf '%s\n' "${XDG_STATE_HOME:-${HOME}/.local/state}/localghost"
  fi
}
if [[ -f "$(localghost_state_dir)/https-enabled" && -z ${LOCALGHOST_ACCEPT_CA_RESET:-} ]]; then
  fail "trusted HTTPS is configured on this machine, and this suite deletes the
  localghost CA volumes; the hub will not start again until you run
  'localghost trust install'. Re-run with LOCALGHOST_ACCEPT_CA_RESET=1 to proceed
  anyway, or point LOCALGHOST_STATE_DIR at a scratch directory to leave your
  own trust configuration untouched"
fi

# Ghost pages: the packaged hub compose mounts this directory read-only into
# Traefik's fallback plugin (see src/localghost/proxy_compose.yaml), the same
# way `_run_proxy` sets it from `registry.registry_dir()` for real runs. It
# must be exported before the first `proxy … up` so every hub start in this
# suite sees it.
LOCALGHOST_REGISTRY_DIR="$(localghost_state_dir)/registry"
export LOCALGHOST_REGISTRY_DIR
mkdir -p "${LOCALGHOST_REGISTRY_DIR}"

for project in localghost "${PROJECT_A}" "${PROJECT_B}" "${HOST_PROJECT}" \
  "${DOCKERFILE_PROJECT}" "${FORWARD_BRIDGE_PROJECT}"; do
  if [[ -n $(docker ps -aq --filter "label=com.docker.compose.project=${project}") ]]; then
    fail "Compose project '${project}' already exists; remove it before running this destructive integration test"
  fi
done
if docker network inspect localghost >/dev/null 2>&1; then
  fail "Docker network 'localghost' already exists; remove it before running this destructive integration test"
fi

OWNS_RESOURCES=1

log 'Validate Compose files'
proxy config --quiet
COMPOSE_PROJECT_NAME="${PROJECT_A}" docker compose -f "${EXAMPLE_COMPOSE_FILE}" config --quiet

log 'Prove consumers fail clearly before the external network exists'
missing_network_log=$(mktemp)
if app "${PROJECT_A}" up -d >"${missing_network_log}" 2>&1; then
  fail 'Fixture unexpectedly started without the external proxy network'
fi
if ! grep -q 'localghost' "${missing_network_log}" || \
  ! grep -Eqi 'not( be)? found' "${missing_network_log}"; then
  sed -n '1,120p' "${missing_network_log}" >&2
  fail 'Missing-network failure did not identify localghost'
fi
rm -f "${missing_network_log}"
app "${PROJECT_A}" down --remove-orphans >/dev/null 2>&1 || true

log 'Start the proxy and verify idempotence and health'
proxy up -d --wait --wait-timeout 90
first_proxy_id=$(proxy ps -q traefik)
proxy up -d --wait --wait-timeout 90
second_proxy_id=$(proxy ps -q traefik)
assert_equal "${first_proxy_id}" "${second_proxy_id}" 'Idempotent proxy container ID'
assert_equal 1 "$(proxy ps -q traefik | wc -l | tr -d ' ')" 'Proxy container count'
assert_equal 1 "$(docker network ls --filter name=^localghost$ --format '{{.Name}}' | wc -l | tr -d ' ')" 'Proxy network count'
wait_for_healthy_proxy
assert_loopback_publication "${second_proxy_id}" "${DEFAULT_PORT}"

log 'Start two isolated consumers and verify primary and secondary routing'
app "${PROJECT_A}" up -d
app "${PROJECT_B}" up -d
a_web_id=$(app "${PROJECT_A}" ps -q web)
a_web_hostname=$(docker inspect --format '{{.Config.Hostname}}' "${a_web_id}")
b_web_id=$(app "${PROJECT_B}" ps -q web)
b_web_hostname=$(docker inspect --format '{{.Config.Hostname}}' "${b_web_id}")
b_web_started_at=$(docker inspect --format '{{.State.StartedAt}}' "${b_web_id}")
a_mailpit_id=$(app "${PROJECT_A}" ps -q mailpit)
a_mailpit_hostname=$(docker inspect --format '{{.Config.Hostname}}' "${a_mailpit_id}")

wait_for_body "${PROJECT_A}.localhost" "Hostname: ${a_web_hostname}" >/dev/null
wait_for_body "${PROJECT_B}.localhost" "Hostname: ${b_web_hostname}" >/dev/null
wait_for_body "mailpit.${PROJECT_A}.localhost" "Hostname: ${a_mailpit_hostname}" >/dev/null

log 'Run and clean up a foreground bridge to an HTTP application on the host'
HOST_DIR=$(mktemp -d)
(
  cd "${HOST_DIR}"
  exec env LOCALGHOST_STATE_DIR="${HOST_DIR}/localghost-state" \
    uv run --frozen --project "${ROOT_DIR}" localghost run \
    --name "${HOST_PROJECT}" --port "${HOST_APP_PORT}" -- \
    python3 "${ROOT_DIR}/tests/fixtures/host-app/server.py" "${HOST_APP_PORT}"
) >"${HOST_DIR}/run.log" 2>&1 &
HOST_RUN_PID=$!
wait_for_body "${HOST_PROJECT}.localhost" \
  'localghost host bridge fixture' >/dev/null
websocket_headers=$(
  curl --noproxy '*' --http1.1 --silent --dump-header - \
    --output /dev/null --max-time 5 --header "Host: ${HOST_PROJECT}.localhost" \
    --header 'Connection: Upgrade' --header 'Upgrade: websocket' \
    --header 'Sec-WebSocket-Version: 13' \
    --header 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' \
    "http://127.0.0.1:${ACTIVE_PORT}/" || [[ $? == 52 ]]
)
[[ ${websocket_headers} == *$'HTTP/1.1 101'* ]] || \
  fail 'Foreground host bridge did not forward a WebSocket upgrade'
host_run_bridge_id=$(docker ps -q --filter 'label=io.localghost.kind=host-run-bridge')
[[ -n ${host_run_bridge_id} ]] || fail 'Foreground host bridge was not created'
kill -TERM "${HOST_RUN_PID}"
if wait "${HOST_RUN_PID}"; then
  fail 'Foreground run command unexpectedly succeeded after SIGTERM'
fi
HOST_RUN_PID=''
for attempt in $(seq 1 20); do
  if [[ -z $(docker ps -aq --filter "id=${host_run_bridge_id}") ]]; then
    break
  fi
  if [[ ${attempt} == 20 ]]; then
    fail 'Foreground host bridge was not removed after termination'
  fi
  sleep 1
done
# The foreground run reconciles the hub with the packaged Compose file,
# which carries the ghost-page registry mount the self-contained
# compose.yaml deliberately omits, so the first CLI reconcile of a
# root-compose hub recreates it once. Adopt the upgraded container as the
# baseline and prove the upgrade actually delivered the registry mount.
cli_proxy_id=$(proxy ps -q traefik)
assert_equal 1 "$(proxy ps -q traefik | wc -l | tr -d ' ')" \
  'Proxy container count after foreground bridge'
docker inspect --format \
  '{{range .Mounts}}{{.Destination}}{{"\n"}}{{end}}' "${cli_proxy_id}" \
  | grep -qx '/var/lib/localghost-registry' || \
  fail 'CLI-reconciled hub is missing the ghost-page registry mount'
wait_for_healthy_proxy
assert_loopback_publication "${cli_proxy_id}" "${DEFAULT_PORT}"
wait_for_body "${PROJECT_B}.localhost" "Hostname: ${b_web_hostname}" >/dev/null

log 'Save, build, and route an application from a Dockerfile'
DOCKERFILE_DIR=$(mktemp -d)
cp "${ROOT_DIR}/tests/fixtures/dockerfile-app/Dockerfile" \
  "${DOCKERFILE_DIR}/Dockerfile"
(
  cd "${DOCKERFILE_DIR}"
  COMPOSE_PROJECT_NAME="${DOCKERFILE_PROJECT}" \
    uv run --frozen --project "${ROOT_DIR}" localghost save \
    --type dockerfile --no-input --port 80
)
dockerfile_app up -d --build
dockerfile_app_id=$(dockerfile_app ps -q app)
dockerfile_app_hostname=$(
  docker inspect --format '{{.Config.Hostname}}' "${dockerfile_app_id}"
)
wait_for_body "${DOCKERFILE_PROJECT}.localhost" \
  "Hostname: ${dockerfile_app_hostname}" >/dev/null

# Exercise the operating system's special-use .localhost resolution as well as
# the explicit Host-header checks above.
localghost_body=$(curl --noproxy '*' --fail --silent --show-error --max-time 5 \
  "http://${PROJECT_A}.localhost:${ACTIVE_PORT}/")
[[ ${localghost_body} == *"Hostname: ${a_web_hostname}"* ]] || \
  fail '.localhost resolver request reached the wrong backend'

unlabelled_status=$(curl --noproxy '*' --silent --output /dev/null --write-out '%{http_code}' \
  --max-time 5 --header "Host: unlabelled.${PROJECT_A}.localhost" \
  "http://127.0.0.1:${ACTIVE_PORT}/")
assert_equal 404 "${unlabelled_status}" 'Unlabelled service response status'

log 'Verify the internal dashboard and absence of an insecure API publication'
dashboard_host=traefik.localhost
if [[ ${ACTIVE_PORT} != 80 ]]; then
  dashboard_host="${dashboard_host}:${ACTIVE_PORT}"
fi
dashboard_root_headers=$(curl --noproxy '*' --silent --dump-header - --output /dev/null \
  --max-time 5 --header "Host: ${dashboard_host}" \
  "http://127.0.0.1:${ACTIVE_PORT}/")
[[ ${dashboard_root_headers} == *$'HTTP/1.1 301'* ]] || \
  fail 'Traefik dashboard root did not return a permanent redirect'
expected_dashboard_location="http://${dashboard_host}/dashboard/"
[[ ${dashboard_root_headers} == *$'Location: '"${expected_dashboard_location}"$'\r'* ]] || \
  fail "Traefik dashboard root did not redirect to ${expected_dashboard_location}"
dashboard_status=$(curl --noproxy '*' --silent --output /dev/null --write-out '%{http_code}' \
  --max-time 5 --header "Host: ${dashboard_host}" \
  "http://127.0.0.1:${ACTIVE_PORT}/dashboard/")
assert_equal 200 "${dashboard_status}" 'Traefik dashboard response status'

log 'Remove one consumer without affecting the proxy or the other consumer'
app "${PROJECT_A}" down --remove-orphans
assert_equal "${cli_proxy_id}" "$(proxy ps -q traefik)" 'Proxy ID after consumer removal'
wait_for_body "${PROJECT_B}.localhost" "Hostname: ${b_web_hostname}" >/dev/null

log 'Restart and reconcile the proxy without restarting consumers'
proxy restart traefik
wait_for_healthy_proxy
assert_equal "${b_web_id}" "$(app "${PROJECT_B}" ps -q web)" 'Consumer ID after proxy restart'
assert_equal "${b_web_started_at}" \
  "$(docker inspect --format '{{.State.StartedAt}}' "${b_web_id}")" \
  'Consumer start time after proxy restart'
wait_for_body "${PROJECT_B}.localhost" "Hostname: ${b_web_hostname}" >/dev/null

proxy up -d --force-recreate --wait --wait-timeout 90 traefik
wait_for_healthy_proxy
assert_equal "${b_web_id}" "$(app "${PROJECT_B}" ps -q web)" 'Consumer ID after proxy reconcile'
assert_equal "${b_web_started_at}" \
  "$(docker inspect --format '{{.State.StartedAt}}' "${b_web_id}")" \
  'Consumer start time after proxy reconcile'
wait_for_body "${PROJECT_B}.localhost" "Hostname: ${b_web_hostname}" >/dev/null

log 'Enable HTTPS and verify the locally bootstrapped trust chain'
proxy stop traefik
proxy rm -f traefik
PUBLIC_ROOT_FILE=$(mktemp)
proxy_https_with_plugins bootstrap run --rm bootstrap --print-root \
  >"${PUBLIC_ROOT_FILE}"
proxy_https_with_plugins traefik up -d --force-recreate --wait --wait-timeout 90
https_proxy_id=$(proxy_https ps -q traefik)
assert_equal "127.0.0.1:${HTTPS_PORT}" \
  "$(docker port "${https_proxy_id}" 443/tcp)" 'HTTPS entrypoint publication'
wait_for_https_body "${PROJECT_B}.localhost" \
  "Hostname: ${b_web_hostname}" >/dev/null
wait_for_body "${PROJECT_B}.localhost" "Hostname: ${b_web_hostname}" >/dev/null
secure_dashboard_headers=$(
  curl --noproxy '*' --http1.1 --silent --dump-header - --output /dev/null \
    --max-time 5 --cacert "${PUBLIC_ROOT_FILE}" \
    --resolve "traefik.localhost:${HTTPS_PORT}:127.0.0.1" \
    "https://traefik.localhost:${HTTPS_PORT}/"
)
[[ ${secure_dashboard_headers} == *$'HTTP/1.1 301'* ]] || \
  fail 'HTTPS dashboard root did not return a permanent redirect'
secure_dashboard_location="https://traefik.localhost:${HTTPS_PORT}/dashboard/"
[[ ${secure_dashboard_headers} == *$'Location: '"${secure_dashboard_location}"$'\r'* ]] || \
  fail "HTTPS dashboard root did not redirect to ${secure_dashboard_location}"

log 'Ghost pages: a remembered but stopped project answers 503'
# Unlike the public compose.yaml (state-free by design; see
# test_compose_contract.py), this packaged hub mounts LOCALGHOST_REGISTRY_DIR
# into the fallback plugin, so this is the first point in the suite where a
# registry entry is actually visible to Traefik. A previously routed project
# has already been taken down twice by now (the foreground host bridge, and
# ${PROJECT_A}); this exercises the same "hub remembers a stopped project"
# path with a synthetic entry rather than racing real container teardown.
GHOST_REGISTRY_FILE="${LOCALGHOST_REGISTRY_DIR}/ghosttest.json"
cat > "${GHOST_REGISTRY_FILE}" <<'JSON'
{
  "hostname": "ghosttest.localhost",
  "name": "ghosttest",
  "directory": "/tmp/ghosttest",
  "type": "django",
  "last_started": "2026-08-30T12:00:00+00:00"
}
JSON

ghost_status=$(curl --noproxy '*' --silent --output /dev/null --write-out '%{http_code}' \
  --max-time 5 --header 'Accept: text/html' "http://ghosttest.localhost:${ACTIVE_PORT}/")
assert_equal 503 "${ghost_status}" 'Ghost page status for remembered project'

ghost_body=$(curl --noproxy '*' --silent --max-time 5 --header 'Accept: text/html' \
  "http://ghosttest.localhost:${ACTIVE_PORT}/")
case "${ghost_body}" in
  *ghosttest*localghost\ restart\ ghosttest*) ;;
  *) fail 'Ghost page body missing project name or restart hint' ;;
esac

rm -f "${GHOST_REGISTRY_FILE}"
GHOST_REGISTRY_FILE=''

log 'Ghost pages: a never-seen host answers 404 with a generic notice'
unknown_status=$(curl --noproxy '*' --silent --output /dev/null --write-out '%{http_code}' \
  --max-time 5 --header 'Accept: text/html' "http://never-seen.localhost:${ACTIVE_PORT}/")
assert_equal 404 "${unknown_status}" 'Unknown host ghost page status'

unknown_body=$(curl --noproxy '*' --silent --max-time 5 --header 'Accept: text/html' \
  "http://never-seen.localhost:${ACTIVE_PORT}/")
case "${unknown_body}" in
  *'No running application'*) ;;
  *) fail 'Unknown host 404 body missing generic not-found marker' ;;
esac

log 'Recreate the proxy on a non-default loopback port'
proxy_https stop traefik
proxy_https rm -f traefik bootstrap
ACTIVE_PORT=${ALTERNATE_PORT}
proxy up -d --wait --wait-timeout 90
alternate_proxy_id=$(proxy ps -q traefik)
assert_loopback_publication "${alternate_proxy_id}" "${ALTERNATE_PORT}"
assert_equal "${b_web_id}" "$(app "${PROJECT_B}" ps -q web)" 'Consumer ID after port change'
wait_for_body "${PROJECT_B}.localhost" "Hostname: ${b_web_hostname}" >/dev/null

log 'Forward a server that localghost did not start'
FORWARD_DIR=$(mktemp -d)
start_forward_server
for attempt in $(seq 1 20); do
  if curl --noproxy '*' --silent --max-time 1 --output /dev/null \
    "http://127.0.0.1:${FORWARD_APP_PORT}/"; then
    break
  fi
  [[ ${attempt} != 20 ]] || fail 'Forward fixture server did not start'
  sleep 0.5
done
FORWARD_STARTED=1
forward_cli forward "${FORWARD_NAME}" "${FORWARD_APP_PORT}" --detach
wait_for_forward_status 200

# Nothing listening: the bridge goes down after its grace period and the
# hostname answers with the ghost page.
stop_forward_server
sleep 7
wait_for_forward_status 503 'is waiting'

# The same server returning brings the route back without any command.
start_forward_server
wait_for_forward_status 200

forward_cli sessions stop "${FORWARD_NAME}"
kill -0 "${FORWARD_SERVER_PID}" 2>/dev/null || \
  fail 'sessions stop on a forward must leave the forwarded server running'
for attempt in $(seq 1 20); do
  if [[ -z $(docker ps -aq --filter "label=com.docker.compose.project=${FORWARD_BRIDGE_PROJECT}") ]]; then
    break
  fi
  [[ ${attempt} != 20 ]] || fail 'Forward bridge container was not removed by sessions stop'
  sleep 1
done
if docker ps --format '{{.Names}}' | grep -q "^${FORWARD_BRIDGE_PROJECT}"; then
  fail 'A localghost-forward container is still running after sessions stop'
fi

log 'All integration checks passed'
