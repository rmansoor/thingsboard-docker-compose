#!/usr/bin/env bash
# ThingsBoard PE single-node sandbox. Needs only Docker (with the compose plugin) and bash:
# macOS, Linux, or Windows through WSL2 (Git Bash works on a best-effort basis).
# Everything else (download, configuration, health checks, data generators) runs in small
# helper containers, so no git, curl, python or sudo is needed on the host.
#
# Builds what was set up by hand on 3-4 December 2026: ThingsBoard PE microservices
# (basic setup) with Kafka, ZooKeeper, Valkey, PostgreSQL, Cassandra (hybrid), HAProxy,
# Prometheus and Grafana, sized for a laptop, all ports on 127.0.0.1 only.
#
#   ./local-sandbox.sh install     download, configure, pull, install, start (first run, ~10 min)
#   ./local-sandbox.sh start       start the containers
#   ./local-sandbox.sh stop        stop the containers (data kept)
#   ./local-sandbox.sh status      containers, memory, activation, login URLs
#   ./local-sandbox.sh telecom     telecom fleet + 24 h history, alarm rules, NOC dashboard,
#                                  then a live data stream in the background
#   ./local-sandbox.sh pump-stop   stop the background data stream
#   ./local-sandbox.sh logs [svc]  follow logs (default tb-monolith; "pump" for the data stream)
#   ./local-sandbox.sh reset       delete all containers and data, start over (asks first)
#
# Settings (environment variables):
#   SANDBOX_DIR   where the compose files live   (default: this script's folder)
#   TB_BRANCH     thingsboard-pe-docker-compose branch (default release-4.4.0.2)
#   LICENSE_KEY   ThingsBoard license secret; optional, otherwise activate in the web UI
#   TB_HEAP       tb-node heap (default 2048M); helper JVMs get 512M
#   MIN_DOCKER_GB minimum memory available to Docker (default 12; 8 GB was shown to thrash)
#   FAULT_RATE    fault probability for the live telecom stream (default 0.01)
#   FORCE=1       skip the memory and port checks
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SANDBOX_DIR=${SANDBOX_DIR:-$SCRIPT_DIR}
TB_BRANCH=${TB_BRANCH:-release-4.4.0.2}
TB_HEAP=${TB_HEAP:-2048M}
MIN_DOCKER_GB=${MIN_DOCKER_GB:-12}
LICENSE_KEY=${LICENSE_KEY:-}
FAULT_RATE=${FAULT_RATE:-0.01}
FORCE=${FORCE:-0}

PY_IMAGE=python:3.13-alpine
ALPINE_IMAGE=alpine:3.20
NET=basic_default              # compose project "basic" (the folder name of the compose files)
TB_URL=http://haproxy          # ThingsBoard as seen from helper containers on $NET
PUMP=tb-telecom-pump
PORTS="80 443 1883 3000 7070 9090 9092 9999"

# Docker Desktop on macOS: its credential helper is not on PATH in every shell
if [ -d /Applications/Docker.app/Contents/Resources/bin ]; then
  export PATH="/Applications/Docker.app/Contents/Resources/bin:$PATH"
fi

# Path of the sandbox as the Docker daemon sees it (Git Bash on Windows needs the C:/... form)
host_path() {
  case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) export MSYS_NO_PATHCONV=1; (cd "$1" && pwd -W) ;;
    *) (cd "$1" && pwd) ;;
  esac
}

bold() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
die() { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
warn() { printf '\033[33mwarning:\033[0m %s\n' "$*" >&2; }

# Helper containers. On Linux they run as the host user so the files they write are not root's.
user_flag() { if [ "$(uname -s)" = Linux ]; then echo "-u $(id -u):$(id -g)"; fi; }
py() {       # python in a container, sandbox folder at /work
  # shellcheck disable=SC2046
  docker run --rm -i $(user_flag) -v "$(host_path "$SANDBOX_DIR"):/work" -w /work "$PY_IMAGE" python -I "$@"
}
py_net() {   # same, on the sandbox network so it can reach ThingsBoard
  # shellcheck disable=SC2046
  docker run --rm -i $(user_flag) --network "$NET" -v "$(host_path "$SANDBOX_DIR"):/work" -w /work "$PY_IMAGE" python -I "$@"
}

# ---------------------------------------------------------------- checks

check_docker() {
  command -v docker >/dev/null || die "docker not found"
  docker info >/dev/null 2>&1 || die "Docker is not running (start Docker Desktop or the docker service)"
  docker compose version >/dev/null 2>&1 || command -v docker-compose >/dev/null \
    || die "the Docker compose plugin is missing"
}

check_memory() {
  local bytes gb other
  bytes=$(docker info --format '{{.MemTotal}}')
  gb=$(( bytes / 1024 / 1024 / 1024 ))
  echo "memory available to Docker: ${gb} GB, CPUs: $(docker info --format '{{.NCPU}}')"
  if [ "$gb" -lt "$((MIN_DOCKER_GB - 1))" ] && [ "$FORCE" != 1 ]; then
    die "the sandbox needs ~10-11 GB; Docker has ${gb} GB. Docker Desktop: Settings > Resources > Memory 16 GB. Linux: a machine with 16 GB RAM. (FORCE=1 to try anyway)"
  fi
  other=$(docker ps --format '{{.Names}}' | grep -v -E "^(basic-|haproxy-certbot$|$PUMP$)" || true)
  if [ -n "$other" ]; then warn "other containers share Docker's memory: $(echo "$other" | tr '\n' ' ')"; fi
}

check_ports() {
  [ "$FORCE" = 1 ] && return 0
  if docker ps --format '{{.Names}}' | grep -q '^haproxy-certbot$'; then return 0; fi  # ours, already up
  local busy="" p
  for p in $PORTS; do
    docker run --rm -p "127.0.0.1:$p:9" "$ALPINE_IMAGE" true >/dev/null 2>&1 || busy="$busy $p"
  done
  [ -z "$busy" ] || die "ports already in use on 127.0.0.1:$busy. Stop whatever uses them (FORCE=1 to skip)."
}

# ---------------------------------------------------------------- download and configuration

fetch() {
  if [ -f "$SANDBOX_DIR/docker-install-tb.sh" ]; then
    echo "compose files already in $SANDBOX_DIR"
    return
  fi
  mkdir -p "$SANDBOX_DIR"
  local extra
  extra=$(ls -A "$SANDBOX_DIR" | grep -v -E '^(local-sandbox\.sh|telecom-.*\.py|SESSION-NOTES\.md|README.*)$' || true)
  [ -z "$extra" ] || die "$SANDBOX_DIR contains other files; set SANDBOX_DIR to an empty or new folder"
  if [ "$SANDBOX_DIR" != "$SCRIPT_DIR" ]; then
    cp "$SCRIPT_DIR"/local-sandbox.sh "$SANDBOX_DIR"/
    cp "$SCRIPT_DIR"/telecom-*.py "$SANDBOX_DIR"/ 2>/dev/null || true
  fi
  py - "$TB_BRANCH" <<'PYFETCH'
import io, sys, tarfile, urllib.request
branch = sys.argv[1]
url = f"https://codeload.github.com/thingsboard/thingsboard-pe-docker-compose/tar.gz/refs/heads/{branch}"
data = urllib.request.urlopen(url, timeout=120).read()
with tarfile.open(fileobj=io.BytesIO(data)) as t:
    members = []
    for m in t.getmembers():
        parts = m.name.split("/", 1)
        if len(parts) < 2 or not parts[1]:
            continue
        m.name = parts[1]
        members.append(m)
    t.extractall(".", members=members, filter="data")
print(f"downloaded thingsboard-pe-docker-compose {branch}")
PYFETCH
  chmod +x "$SANDBOX_DIR"/*.sh
}

configure() {
  # Idempotent edits of the stock files; each one is checked, so an upstream change is reported.
  py - "$TB_HEAP" "$LICENSE_KEY" <<'PYCONF'
import re, sys
heap, license_key = sys.argv[1:3]
changed = []

def load(p): return open(p).read()
def save(p, s, old):
    if s != old:
        open(p, "w").write(s); changed.append(p)

def setkv(path, key, value):
    s = load(path); old = s
    line = f"{key}={value}"
    if re.search(rf"^#?\s*{key}=.*$", s, re.M):
        s = re.sub(rf"^#?\s*{key}=.*$", line, s, count=1, flags=re.M)
    else:
        s = s.rstrip("\n") + "\n" + line + "\n"
    save(path, s, old)

def need(cond, what):
    if not cond: sys.exit(f"configure: could not apply '{what}'; upstream files changed?")

# .env: hybrid database, Kafka, Valkey, monitoring, 512M heap for helper JVMs
for k, v in [("TB_SETUP", "basic"), ("DATABASE", "hybrid"), ("TB_QUEUE_TYPE", "kafka"), ("CACHE", "valkey"),
             ("MONITORING_ENABLED", "true"), ("JAVA_OPTS", '"-Xmx512M -Xms256M -Xss384k"')]:  # quoted: upstream scripts `source .env`
    setkv(".env", k, v)

setkv("kafka.env", "KAFKA_HEAP_OPTS", "-Xmx1G -Xms1G")
if license_key:
    setkv("tb-node.env", "TB_LICENSE_SECRET", license_key)

# basic/docker-compose.yml
p = "basic/docker-compose.yml"; s = load(p); old = s
m = re.search(r"(  tb-monolith:\n(?:(?!\n  \S).)*?\n      JAVA_OPTS: )\"[^\"]*\"", s, re.S)
need(m, "tb-monolith heap")
s = s[:m.start()] + m.group(1) + f'"-Xmx{heap} -Xms1024M -Xss384k"' + s[m.end():]
s = re.sub(r"(  tb-js-executor:\n    restart: always\n    image: .*\n    deploy:\n      replicas: )\d+", r"\g<1>2", s)
need(re.search(r"tb-js-executor:\n    restart: always\n    image: .*\n    deploy:\n      replicas: 2", s), "js-executor replicas")
for svc in ("tb-snmp-transport", "tb-lwm2m-transport", "tb-vc-executor"):   # not needed, saves ~1 GB
    if not re.search(rf"  {svc}:\n    restart: always\n    deploy:\n      replicas: 0", s):
        s, n = re.subn(rf"(  {svc}:\n    restart: always\n)", r"\g<1>    deploy:\n      replicas: 0\n", s)
        need(n == 1, f"{svc} off")
save(p, s, old)

p = "basic/docker-compose.hybrid.yml"; s = load(p); old = s
if "MAX_HEAP_SIZE" not in s:
    s, n = re.subn(r'(    image: "cassandra:[^"]+"\n)', r"\g<1>    environment:\n      MAX_HEAP_SIZE: 1536M\n", s)
    need(n == 1, "Cassandra heap")
s = s.replace("      HEAP_NEWSIZE: 400M\n", "")
save(p, s, old)

# every published port on 127.0.0.1 only (stock Kafka/Valkey images get no security fixes)
for p in ("basic/docker-compose.yml", "basic/docker-compose.kafka.yml", "basic/docker-compose.prometheus-grafana.yml"):
    s = load(p); old = s
    s = re.sub(r'^(\s*- )"?(\d+:\d+(?:/udp)?)"?\s*$', r'\g<1>"127.0.0.1:\g<2>"', s, flags=re.M)
    save(p, s, old)

print("configuration:", ", ".join(sorted(set(changed))) if changed else "already up to date")
PYCONF
}

data_folders() {
  # Create the bind-mounted folders and give them the owners the images run as
  # (upstream does this with sudo; a root helper container does it without).
  (cd "$SANDBOX_DIR" && ./docker-create-log-folders.sh --skipChown >/dev/null)
  local list
  list=$(cd "$SANDBOX_DIR" && bash -c 'source compose-utils.sh; permissionList' | awk 'NF==3{print $1":"$2" "$3}')
  printf '%s\n' "$list" | docker run --rm -i -v "$(host_path "$SANDBOX_DIR"):/work" -w /work "$ALPINE_IMAGE" \
    sh -c 'while read -r owner dir; do [ -n "$dir" ] && mkdir -p "$dir" && chown -R "$owner" "$dir"; done'
}

# ---------------------------------------------------------------- helpers

in_dir() {
  [ -f "$SANDBOX_DIR/docker-install-tb.sh" ] || die "no sandbox in $SANDBOX_DIR (run install)"
  cd "$SANDBOX_DIR"
}

net_up() { docker network inspect "$NET" >/dev/null 2>&1; }

login_code() {   # 401 = ThingsBoard answers (bad login), 200 = ok, 000 = nothing listening
  if ! net_up; then echo 000; return; fi
  py_net - "$TB_URL" 2>/dev/null <<'PYHTTP' || echo 000
import json, sys, urllib.request, urllib.error
req = urllib.request.Request(sys.argv[1] + "/api/auth/login", method="POST",
                             data=json.dumps({"username": "x", "password": "x"}).encode(),
                             headers={"Content-Type": "application/json"})
try:
    print(urllib.request.urlopen(req, timeout=5).status)
except urllib.error.HTTPError as e:
    print(e.code)
except Exception:
    print("000")
PYHTTP
}

wait_up() {
  printf 'waiting for ThingsBoard '
  for _ in $(seq 1 90); do
    case "$(login_code)" in 200|401) echo " up"; return 0 ;; esac
    if docker ps -a --filter name=basic- --format '{{.Status}}' | grep -q Restarting; then printf '!'; else printf '.'; fi
    sleep 5
  done
  echo; die "ThingsBoard did not answer within 7.5 minutes; see ./local-sandbox.sh logs"
}

users() {
  docker exec basic-postgres-1 psql -U postgres -d thingsboard -Atc "select count(*) from tb_user;" 2>/dev/null || echo "?"
}

compose_pull() {
  (cd basic && docker compose --env-file ../.env -f docker-compose.yml -f docker-compose.valkey.yml \
     -f docker-compose.hybrid.yml -f docker-compose.kafka.yml -f docker-compose.prometheus-grafana.yml pull -q)
}

activation_help() {
  cat <<'EOF'

Next: activate the instance (PE 4.4 has no default users)
  1. Open http://localhost
  2. Activate with your license / Development key (or the trial option offered)
  3. Create the system administrator account; keep "Set up a demo tenant" ticked
  4. Then: ./local-sandbox.sh telecom   (telecom fleet, alarms, NOC dashboard, live data)
EOF
}

# ---------------------------------------------------------------- commands

cmd_install() {
  check_docker
  bold "Checks"; check_memory; check_ports
  bold "Compose files ($TB_BRANCH)"; fetch
  bold "Configuration"; configure
  in_dir
  bold "Data folders"; data_folders
  bold "Pulling images (first time ~10 GB)"; compose_pull
  if [ -n "$(ls -A tb-node/postgres 2>/dev/null)" ]; then
    bold "Database already installed; skipping install (./local-sandbox.sh reset to start over)"
  else
    bold "Installing database schemas (PostgreSQL + Cassandra)"
    ./docker-install-tb.sh --loadDemo > install.log 2>&1 || { tail -30 install.log; die "install failed, see install.log"; }
    tail -3 install.log
  fi
  cmd_start
}

cmd_start() {
  check_docker; in_dir
  configure >/dev/null   # idempotent; applies config fixes to existing sandboxes
  bold "Starting"
  ./docker-start-services.sh 2>&1 | grep -E "Started|Removed|Error" | sed 's/^ *//' || true
  wait_up
  cmd_status
}

cmd_stop() {
  check_docker; in_dir
  pump_stop quiet
  bold "Stopping (data kept)"
  ./docker-stop-services.sh 2>&1 | tail -1
}

cmd_status() {
  check_docker; in_dir
  bold "Containers"
  docker ps -a --filter name=basic- --filter name=haproxy-certbot --filter "name=$PUMP" \
    --format 'table {{.Names}}\t{{.Status}}'
  docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' 2>/dev/null | grep -E '^(basic-|haproxy)' \
    | awk '{v=$2; if(v~/GiB/){sub("GiB","",v);s+=v*1024}else{sub("MiB","",v);s+=v}} END{if(s) printf "memory in use: %.1f GB\n", s/1024}' || true
  local code u
  code=$(login_code); u=$(users)
  bold "ThingsBoard"
  case "$code" in
    200|401) echo "web UI:   http://localhost" ;;
    *)       echo "web UI:   not answering yet" ;;
  esac
  echo "grafana:  http://localhost:3000  (admin / $(grep -m1 GF_SECURITY_ADMIN_PASSWORD basic/monitoring/grafana/config.monitoring 2>/dev/null | cut -d= -f2))"
  echo "devices:  MQTT localhost:1883, HTTP http://localhost/api/v1/<token>/telemetry, CoAP localhost:5683/udp"
  if [ "$u" = "0" ]; then activation_help
  elif [ "$u" != "?" ]; then echo "users:    $u (demo tenant: tenant@thingsboard.org / tenant)"; fi
  if docker ps --format '{{.Names}}' | grep -q "^$PUMP$"; then
    echo "pump:     running (./local-sandbox.sh logs pump)"
  fi
}

cmd_telecom() {
  check_docker; in_dir
  net_up || die "the sandbox is not running (./local-sandbox.sh start)"
  if [ "$(users)" = "0" ]; then activation_help; exit 1; fi
  for f in telecom-pump.py telecom-setup.py; do [ -f "$f" ] || die "$f not found in $SANDBOX_DIR"; done
  bold "Telecom fleet (180 devices) and 24 h of history"
  py_net telecom-pump.py --url "$TB_URL" --backfill-hours 24 --duration 1 2>&1 | tr '\r' '\n' | grep -E "Fleet|done|Stopped|!" || true
  bold "Alarm rules and NOC dashboard"
  py_net telecom-setup.py --url "$TB_URL" | sed "s#$TB_URL#http://localhost#"
  pump_stop quiet
  bold "Live data stream (background container $PUMP)"
  # shellcheck disable=SC2046
  docker run -d --name "$PUMP" $(user_flag) --network "$NET" -v "$(host_path "$SANDBOX_DIR"):/work" -w /work \
    "$PY_IMAGE" python -I -u telecom-pump.py --url "$TB_URL" --fault-rate "$FAULT_RATE" >/dev/null
  echo "running; ./local-sandbox.sh logs pump to watch, ./local-sandbox.sh pump-stop to stop"
  echo "dashboard: http://localhost -> Dashboards -> Telecom NOC (login tenant@thingsboard.org / tenant)"
}

pump_stop() {
  if docker ps -a --format '{{.Names}}' | grep -q "^$PUMP$"; then
    docker rm -f "$PUMP" >/dev/null
    if [ "${1:-}" != quiet ]; then echo "pump stopped"; fi
  elif [ "${1:-}" != quiet ]; then
    echo "pump is not running"
  fi
  return 0
}

cmd_logs() {
  check_docker
  if [ "${1:-}" = pump ]; then docker logs -f --tail 20 "$PUMP"; else docker logs -f --tail 100 "basic-${1:-tb-monolith}-1"; fi
}

cmd_reset() {
  check_docker; in_dir
  printf 'This deletes every ThingsBoard container and ALL data in %s (PostgreSQL, Cassandra, Valkey). Type "reset" to continue: ' "$SANDBOX_DIR"
  read -r answer
  [ "$answer" = reset ] || die "cancelled"
  pump_stop quiet
  ./docker-remove-services.sh >/dev/null 2>&1 || true
  docker run --rm -v "$(host_path "$SANDBOX_DIR"):/work" "$ALPINE_IMAGE" \
    sh -c 'rm -rf /work/tb-node/postgres /work/tb-node/cassandra /work/tb-node/valkey-data /work/tb-node/log/* /work/tb-node/data/*'
  rm -f install.log
  echo "reset done; run ./local-sandbox.sh install"
}

[[ "${BASH_SOURCE[0]}" == "$0" ]] || return 0   # sourced (tests): define functions only

case "${1:-help}" in
  install)   cmd_install ;;
  start)     cmd_start ;;
  stop)      cmd_stop ;;
  status)    cmd_status ;;
  telecom)   cmd_telecom ;;
  pump-stop) pump_stop ;;
  logs)      cmd_logs "${2:-}" ;;
  reset)     cmd_reset ;;
  *)         sed -n '2,31p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' ;;
esac
