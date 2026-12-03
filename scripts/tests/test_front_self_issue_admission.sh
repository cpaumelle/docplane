#!/usr/bin/env bash
# Behaviour test for the front's optional self-issue admission policy
# (mkdocs/docplane-front.conf, `include /etc/nginx/docplane/self-issue-admission.d/*.conf`).
#
# Real containers: the repository's front configuration in nginx:1.27-alpine, a stub docs-api
# that mints only when the front injected the admission marker, and a routed proxy that appends
# its TCP peer to whatever X-Forwarded-For the client wrote (the behaviour of a reverse proxy
# that trusts client forwarding headers, which is the hard case). Clients sit on a "fabric"
# network (10.231.7.0/24) and a "WAN" network (198.51.100.0/24).
#
# Requires docker. Creates only uniquely named networks/containers and removes them on exit.
set -uo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
FRONT_CONF="$REPO/mkdocs/docplane-front.conf"
IMG=${NGINX_IMAGE:-nginx:1.27-alpine}
P="dpadm$$"
W=$(mktemp -d)
pass=0; fail=0
ok()  { pass=$((pass+1)); echo "  ok    $*"; }
bad() { fail=$((fail+1)); echo "  FAIL  $*"; }
cleanup() {
  docker rm -f "$P-front" "$P-api" "$P-proxy" >/dev/null 2>&1
  docker network rm "$P-fab" "$P-wan" "$P-dp" >/dev/null 2>&1
  rm -rf "$W"
}
trap cleanup EXIT

PROXY_IP=192.0.2.200; FABRIC=10.231.7; AGENT=$FABRIC.28; OPERATOR=$FABRIC.11; WAN=198.51.100.208
docker network create --subnet $FABRIC.0/24 "$P-fab" >/dev/null || { echo "cannot create test networks"; exit 1; }
docker network create --subnet 198.51.100.0/24 "$P-wan" >/dev/null || { echo "cannot create test networks"; exit 1; }
docker network create --subnet 192.0.2.0/24 "$P-dp" >/dev/null || { echo "cannot create test networks"; exit 1; }

# Stub docs-api: mints (201) only on the exact route with the front's admission marker, and
# echoes what the front told it about the caller. Every other request is 401 from upstream.
mkdir -p "$W/api" "$W/html" "$W/policy" "$W/empty" "$W/proxy"
cat > "$W/api/default.conf" <<'NGX'
server {
  listen 8010;
  location = /api/v1/auth/self-issue {
    default_type application/json;
    if ($http_x_docplane_fabric_admission != "1") { return 403 '{"code":"FABRIC_ADMISSION_REQUIRED"}'; }
    return 201 '{"minted":true,"source":"$http_x_docplane_source_ip","xff":"$http_x_forwarded_for"}';
  }
  location / { return 401 'upstream'; }
}
NGX
cat > "$W/proxy/default.conf" <<NGX
server {
  listen 80;
  # Resolved per request: the front is recreated between sections. Without a URI part the
  # request line is passed exactly as the client sent it.
  resolver 127.0.0.11 valid=1s;
  set \$front $P-front;
  location / {
    proxy_pass http://\$front:80;
    proxy_set_header Host \$host;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
  }
}
NGX
echo '<html>docs</html>' > "$W/html/index.html"
# An example deployment policy: trust only the routed proxy for the client address, take the
# LAST hop, refuse one named host, admit the fabric, refuse everything else.
cat > "$W/policy/site.conf" <<NGX
set_real_ip_from $PROXY_IP;
real_ip_header X-Forwarded-For;
real_ip_recursive off;
deny $AGENT;
allow $FABRIC.0/24;
deny all;
NGX

docker run -d --name "$P-api" --network "$P-dp" --network-alias docs-api \
  -v "$W/api/default.conf:/etc/nginx/conf.d/default.conf:ro" "$IMG" >/dev/null
start_front() { # <admission dir to mount, or "none">
  docker rm -f "$P-front" >/dev/null 2>&1
  local m=()
  [[ $1 != none ]] && m=(-v "$1:/etc/nginx/docplane/self-issue-admission.d:ro")
  docker run -d --name "$P-front" --network "$P-dp" \
    -v "$FRONT_CONF:/etc/nginx/conf.d/default.conf:ro" -v "$W/html:/usr/share/nginx/html:ro" \
    "${m[@]}" "$IMG" >/dev/null
  for _ in $(seq 1 40); do
    docker exec "$P-front" wget -q -O /dev/null http://127.0.0.1/ 2>/dev/null && return 0; sleep 0.25; done
  echo "front did not start:"; docker logs "$P-front" 2>&1 | tail -5; return 1
}
docker run -d --name "$P-proxy" --network "$P-dp" --ip $PROXY_IP \
  -v "$W/proxy/default.conf:/etc/nginx/conf.d/default.conf:ro" "$IMG" >/dev/null
docker network connect "$P-fab" "$P-proxy"; docker network connect "$P-wan" "$P-proxy"
PROXY_FAB=$(docker inspect -f "{{(index .NetworkSettings.Networks \"$P-fab\").IPAddress}}" "$P-proxy")
PROXY_WAN=$(docker inspect -f "{{(index .NetworkSettings.Networks \"$P-wan\").IPAddress}}" "$P-proxy")

# call <client ip> <method> <path> [extra curl args...] -> "<status> <body>"
call() {
  local ip=$1 method=$2 path=$3; shift 3
  local net="$P-fab" target=$PROXY_FAB
  [[ $ip == 198.51.100.* ]] && { net="$P-wan"; target=$PROXY_WAN; }
  local out
  out=$(docker run --rm --network "$net" --ip "$ip" "$IMG" \
    curl -s -m 8 --path-as-is -X "$method" -w '\n%{http_code}' "$@" "http://$target$path" 2>/dev/null)
  printf '%s %s\n' "${out##*$'\n'}" "$(printf '%s' "${out%$'\n'*}" | tr '\n' ' ')"
}
expect() { # <label> <want status> <got "status body"> [body substring]
  local label=$1 want=$2 got=$3 sub=${4:-}
  if [[ ${got%% *} == "$want" && ( -z $sub || $got == *"$sub"* ) ]]; then ok "$label -> $want"; else bad "$label: want $want${sub:+ with $sub}, got: $got"; fi
}

echo "== A. no policy mounted: admission unchanged (the include matches nothing)"
start_front none || exit 1
docker exec "$P-front" nginx -t >/dev/null 2>&1 && ok "nginx -t with no policy directory" || bad "nginx -t with no policy directory"
expect "fabric host self-issues" 201 "$(call $OPERATOR POST /api/v1/auth/self-issue)" '"minted":true'
expect "named host self-issues (no policy refuses it)" 201 "$(call $AGENT POST /api/v1/auth/self-issue)" '"minted":true'
start_front "$W/empty" || exit 1
expect "empty policy directory: unchanged" 201 "$(call $AGENT POST /api/v1/auth/self-issue)" '"minted":true'

echo "== B. policy mounted"
start_front "$W/policy" || exit 1
docker exec "$P-front" nginx -t >/dev/null 2>&1 && ok "nginx -t with the policy" || bad "nginx -t with the policy"
r=$(call $OPERATOR POST /api/v1/auth/self-issue)
expect "fabric operator self-issues" 201 "$r" '"minted":true'
expect "  source evidence is the real client" 201 "$r" "\"source\":\"$OPERATOR\""
expect "  forwarded-for sent upstream is the real client only" 201 "$r" "\"xff\":\"$OPERATOR\""
r=$(call $OPERATOR POST /api/v1/auth/self-issue -H "X-Forwarded-For: $AGENT")
expect "operator writing the refused host as a hop is still the operator" 201 "$r" "\"source\":\"$OPERATOR\""
expect "refused host" 403 "$(call $AGENT POST /api/v1/auth/self-issue)"
expect "refused host, GET (refused before the method check)" 403 "$(call $AGENT GET /api/v1/auth/self-issue)"
expect "refused host forging one fabric hop" 403 "$(call $AGENT POST /api/v1/auth/self-issue -H "X-Forwarded-For: $OPERATOR")"
expect "refused host forging a chain" 403 "$(call $AGENT POST /api/v1/auth/self-issue -H "X-Forwarded-For: $OPERATOR, $FABRIC.12")"
expect "refused host forging X-Real-IP" 403 "$(call $AGENT POST /api/v1/auth/self-issue -H "X-Real-IP: $OPERATOR")"
expect "refused host forging the internal headers" 403 "$(call $AGENT POST /api/v1/auth/self-issue -H "X-DocPlane-Fabric-Admission: 1" -H "X-DocPlane-Source-IP: $OPERATOR")"
expect "WAN client" 403 "$(call $WAN POST /api/v1/auth/self-issue)"
expect "WAN client forging a fabric hop" 403 "$(call $WAN POST /api/v1/auth/self-issue -H "X-Forwarded-For: $OPERATOR")"

echo "== C. other spellings of the route never mint for the refused host"
for path in '//api/v1/auth/self-issue' '/api/v1/auth/./self-issue' '/api/v1/x/../auth/self-issue' '/api/v1/auth/self%2Dissue' '/api/v1/auth/self-issue?x=1'; do
  expect "$path" 403 "$(call $AGENT POST "$path")"
done
for path in '/api/v1/auth/self-issue/' '/api/v1/auth/self-issue%2F' '/API/v1/auth/self-issue' '/api/v1//auth/self-issue/'; do
  r=$(call $AGENT POST "$path"); [[ $r != 201* && $r != 000* ]] && ok "$path -> ${r%% *} (no mint)" || bad "$path minted: $r"
done
r=$(call $AGENT POST /api/v1/auth/self-issue/ -H "X-DocPlane-Fabric-Admission: 1"); [[ $r != 201* && $r != 000* ]] && ok "trailing slash with a forged marker -> ${r%% *} (marker cleared)" || bad "trailing slash with forged marker minted: $r"

echo "== D. the rest of the front is unaffected for the refused host and the WAN client"
for ip in $AGENT $WAN; do
  expect "$ip rendered page" 200 "$(call $ip GET /)"
  expect "$ip token API reaches docs-api" 401 "$(call $ip GET '/api/v1/search?q=x')" upstream
  expect "$ip /healthz reaches docs-api" 401 "$(call $ip GET /healthz)" upstream
done

echo "== E. fails closed when the routed proxy is not the trusted address"
sed "s/^set_real_ip_from .*/set_real_ip_from 192.0.2.250;/" "$W/policy/site.conf" > "$W/empty/site.conf"
start_front "$W/empty" || exit 1
expect "fabric operator, proxy address not trusted" 403 "$(call $OPERATOR POST /api/v1/auth/self-issue)"
rm -f "$W/empty/site.conf"

echo
echo "passed: $pass failed: $fail"
[[ $fail -eq 0 ]]
