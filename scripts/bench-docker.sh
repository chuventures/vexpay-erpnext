#!/usr/bin/env bash
# Runs this app on a fresh ERPNext bench in Docker, on the official frappe_docker images
# (frappe/erpnext:version-15 / version-16) with MariaDB and Redis.
#
#   scripts/bench-docker.sh 15|16 [stage] [--keep]
#
# Stages (default `all` = setup, missing, tests, then e2e when VEXPAY_E2E_API is set):
#   setup     start the containers, `bench get-app` payments (version-N) and this app from the local
#             folder, new site, install erpnext, payments and vexpay_erpnext
#   missing   a second site with ERPNext only, on a bench without the payments app: install-app
#             vexpay_erpnext must stop and name it (run before payments is fetched, so it is part of setup)
#   tests     copy the app in again and run `bench run-tests --app vexpay_erpnext` (VEX Pay mocked)
#   e2e       a Payment Request paid end to end against the LOCAL VEX Pay stack (scripts/e2e_local.py):
#             settings saved with a real key check and webhook registration, the emailed pay link opens
#             the hosted checkout (reused on a second click), the buyer pays (sandbox C2P through
#             plugin-opencart/docker/pay-local.mjs), VEX Pay's webhook marks the Payment Request paid
#             with one submitted Payment Entry, a replayed webhook changes nothing, the return page says paid.
#             Needs VEXPAY_E2E_API=http://host.docker.internal:<port> (local only, anything else is
#             refused) and VEXPAY_E2E_KEY (default dev-local-api-key-sandbox, the seeded sandbox tenant).
#             Then the webhook is turned off and a second request is paid by the 10-minute check alone.
#             Monorepo only: it pays with plugin-opencart's pay-local.mjs and reads the local Postgres
#             (VEXPAY_E2E_PG_CONTAINER, default vex-local-postgres-1) for the delivered webhook.
#   getapp    `bench get-app` from a git URL or path (VEXPAY_GETAPP_SRC, e.g. a release dry run's mirror)
#             on a clean bench and install it on a new site: the release check of task 4.1
#   clean     remove the containers
#
# Takes the lock $VEXPAY_DOCKER_LOCK (default /tmp/vex-plugin-docker.lock) so it never runs next to
# another plugin's Docker tests, and removes its containers at the end unless --keep.
set -euo pipefail

V=${1:-}
case "$V" in 15|16) ;; *) echo "usage: $0 15|16 [setup|tests|e2e|getapp|clean|all] [--keep]" >&2; exit 2 ;; esac
STAGE=${2:-all}
KEEP=0; [ "${3:-}" = --keep ] && KEEP=1
[ "$STAGE" = all ] || KEEP=1   # single stages work on a kept bench

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
REPO="$(cd "$APP_DIR/../../.." && pwd)"
IMAGE=frappe/erpnext:version-$V
# frappe_docker's database for each version (v16's schema needs MariaDB 11).
DB_IMAGE=mariadb:10.6; [ "$V" = 16 ] && DB_IMAGE=mariadb:11.8
NAME=vxe$V
NET=$NAME-net
# bench serve listens on the same port inside and outside, so links built from host_name work for
# the browser, for VEX Pay's webhook and for wkhtmltopdf (the Payment Request email attaches a PDF).
PORT=${VEXPAY_E2E_PORT:-80$V}
SITE=test_site
LOCK=${VEXPAY_DOCKER_LOCK:-/tmp/vex-plugin-docker.lock}

clean() {
  docker rm -f "$NAME" "$NAME-db" "$NAME-redis" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
if [ "$STAGE" = clean ]; then clean; echo removed; exit 0; fi

until mkdir "$LOCK" 2>/dev/null; do echo "waiting for the Docker lock $LOCK"; sleep 20; done
finish() {
  [ "$KEEP" = 1 ] || clean
  rmdir "$LOCK" 2>/dev/null || true
}
trap finish EXIT

b() { docker exec -u frappe -w /home/frappe/frappe-bench "$NAME" bash -lc "$1"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

copy_app() {
  # bench get-app wants a git repository; the copy has no .git, caches or the mirror-only contract.
  docker exec -u root "$NAME" bash -c 'rm -rf /tmp/src && mkdir /tmp/src'
  COPYFILE_DISABLE=1 tar --no-xattrs -C "$APP_DIR" --exclude .git --exclude __pycache__ --exclude .venv --exclude .pytest_cache -cf - . | docker exec -i -u root "$NAME" tar -C /tmp/src -xf -
  docker exec -u root "$NAME" bash -c 'chown -R frappe /tmp/src'
  b 'cd /tmp/src && git init -q && git add -A && git -c user.name=x -c user.email=x@example.com commit -qm local'
}

start() {
  clean
  docker network create "$NET" >/dev/null
  docker run -d --name "$NAME-db" --network "$NET" --network-alias db -e MYSQL_ROOT_PASSWORD=root "$DB_IMAGE" \
    --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci --skip-character-set-client-handshake >/dev/null
  docker run -d --name "$NAME-redis" --network "$NET" --network-alias redis redis:7-alpine >/dev/null
  docker run -d --name "$NAME" --network "$NET" --add-host host.docker.internal:host-gateway -p "$PORT:$PORT" \
    --entrypoint sleep "$IMAGE" infinity >/dev/null
  until docker exec "$NAME-db" mariadb-admin -uroot -proot ping >/dev/null 2>&1 \
     || docker exec "$NAME-db" mysqladmin -uroot -proot ping >/dev/null 2>&1; do sleep 2; done
  # The image keeps the built assets in the bench folder; frappe_docker mounts them as sites/assets.
  b 'ln -sfn ../assets sites/assets'
  b 'bench set-config -g db_host db && bench set-config -g redis_cache redis://redis:6379 \
     && bench set-config -g redis_queue redis://redis:6379 && bench set-config -g redis_socketio redis://redis:6379'
  echo "== ERPNext $(b 'env/bin/python -c "import erpnext; print(erpnext.__version__)"'), Frappe $(b 'env/bin/python -c "import frappe; print(frappe.__version__)"')"
}

new_site() {
  b "bench new-site --db-root-password root --admin-password admin --mariadb-user-host-login-scope=% $1" >/dev/null
}

setup() {
  start
  copy_app
  echo "== bench get-app vexpay_erpnext (from the local folder)"
  b 'bench get-app --skip-assets vexpay_erpnext /tmp/src' >/dev/null
  b 'test -d apps/vexpay_erpnext' || fail "get-app did not fetch vexpay_erpnext"

  echo "== a site without the payments app: install-app stops and names it"
  new_site missing_site
  b 'bench --site missing_site install-app erpnext' >/dev/null
  if out=$(b 'bench --site missing_site install-app vexpay_erpnext' 2>&1); then
    fail "install-app vexpay_erpnext worked without payments: $out"
  fi
  echo "$out" | grep -q payments || fail "install-app failed without naming payments: $(echo "$out" | tail -5)"
  echo "   refused: $(echo "$out" | grep -i payments | tail -1)"
  b 'bench --site missing_site list-apps' | grep -q vexpay_erpnext && fail "vexpay_erpnext got installed on missing_site"

  echo "== bench get-app payments (version-$V), new site, install the three apps"
  b "bench get-app --skip-assets --branch version-$V payments" >/dev/null
  new_site "$SITE"
  b "bench --site $SITE install-app erpnext" >/dev/null
  b "bench --site $SITE install-app payments" >/dev/null
  b "bench --site $SITE install-app vexpay_erpnext"
  b "bench --site $SITE list-apps"
  b "bench --site $SITE set-config allow_tests true && bench --site $SITE set-config developer_mode 0"
}

tests() {
  copy_app
  b 'rsync -a --delete --exclude .git /tmp/src/ apps/vexpay_erpnext/ 2>/dev/null || (rm -rf apps/vexpay_erpnext/vexpay_erpnext && cp -r /tmp/src/vexpay_erpnext apps/vexpay_erpnext/)'
  echo "== bench run-tests --app vexpay_erpnext (ERPNext v$V)"
  b "bench --site $SITE migrate >/dev/null && CI=Yes TYPE=server bench --site $SITE run-tests --app vexpay_erpnext" 2>&1 | tail -25
  [ "${PIPESTATUS[0]}" = 0 ] || fail "bench tests failed on v$V"
}

e2e() {
  API=${VEXPAY_E2E_API:?set VEXPAY_E2E_API=http://host.docker.internal:<port> (local VEX Pay)}
  case $API in http://host.docker.internal:*) ;; *) fail "VEXPAY_E2E_API must be a local VEX Pay on host.docker.internal, not $API" ;; esac
  KEY=${VEXPAY_E2E_KEY:-dev-local-api-key-sandbox}
  HOST_API=${API/host.docker.internal/localhost}
  curl -fsS "$HOST_API/health" >/dev/null || fail "no VEX Pay at $HOST_API"
  docker cp "$APP_DIR/scripts/e2e_local.py" "$NAME:/tmp/e2e_local.py"
  # Runs one step; shows its "   " lines, or everything when it fails; prints its KEY=value lines.
  py() {
    local out
    out=$(b "cd sites && E2E_API='$API' E2E_KEY='$KEY' E2E_PORT='$PORT' ../env/bin/python /tmp/e2e_local.py $SITE $*" 2>&1) \
      || { echo "$out" | grep -v -E 'Property|CSSStyle' | tail -40 >&2; fail "e2e step $1"; }
    echo "$out" | grep -E '^   ' >&2 || true
    echo "$out" | grep -E '^[A-Z]+=' || true
  }

  echo "== ERPNext v$V against the local VEX Pay ($HOST_API)"
  curl -fsS -o /dev/null "http://localhost:$PORT/api/method/ping" 2>/dev/null \
    || b "nohup bench --site $SITE serve --port $PORT >/tmp/serve.log 2>&1 &"
  for _ in $(seq 1 60); do curl -fsS -o /dev/null "http://localhost:$PORT/api/method/ping" && break; sleep 2; done
  curl -fsS -o /dev/null "http://localhost:$PORT/api/method/ping" || fail "bench serve did not start"

  py setup >/dev/null
  PR=$(py invoice | sed -n 's/^PR=//p')
  LINK=$(py emailed-link "$PR" | sed -n 's/^LINK=//p')
  [ -n "$LINK" ] || fail "no pay link in the Payment Request email"
  LINK_HOST=$(echo "$LINK" | sed -E 's#^https?://[^/]+#http://localhost:'"$PORT"'#')
  echo "   emailed link: $LINK"
  CHECKOUT=$(curl -s -o /dev/null -w '%{redirect_url}' "$LINK_HOST")
  case $CHECKOUT in */pay/*) ;; *) fail "the pay link did not redirect to the hosted checkout: '$CHECKOUT'" ;; esac
  AGAIN=$(curl -s -o /dev/null -w '%{redirect_url}' "$LINK_HOST")
  [ "$CHECKOUT" = "$AGAIN" ] || fail "a second click made another session: $AGAIN"
  echo "   hosted checkout: $CHECKOUT (reused on the second click)"
  SLUG=${CHECKOUT##*/pay/}
  curl -fsS "$HOST_API/checkout/$SLUG" >/dev/null || fail "the hosted checkout session is not readable on VEX Pay"
  py check-session "$PR" >/dev/null
  # The page itself is the dashboard's (CHECKOUT_BASE_URL); checked when it runs, the API read above is enough.
  if code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 180 "$CHECKOUT") && [ "$code" = 200 ]; then
    echo "   hosted checkout page: 200"
  else
    echo "   hosted checkout page not served ($code): is the dashboard running at CHECKOUT_BASE_URL?"
  fi

  echo "== the buyer pays (sandbox C2P)"
  VEXPAY_E2E_API=$API node "$REPO/packages/vexpay/plugin-opencart/docker/pay-local.mjs" "$CHECKOUT"

  echo "== VEX Pay's webhook marks the Payment Request paid"
  py wait-paid "$PR" >/dev/null
  PG=${VEXPAY_E2E_PG_CONTAINER:-vex-local-postgres-1}
  docker exec "$PG" psql -U vexpay_app -d vex -Atc "select json_build_object('event', event, 'data', payload, 'timestamp', \"createdAt\")::text from \"WebhookDelivery\" where event = 'payment.completed' and status = 'success' order by \"createdAt\" desc limit 1" > "${TMPDIR:-/tmp}/vxe-delivery.json"
  grep -q "$PR" "${TMPDIR:-/tmp}/vxe-delivery.json" || fail "the last delivered payment.completed is not for $PR"
  docker cp "${TMPDIR:-/tmp}/vxe-delivery.json" "$NAME:/tmp/delivery.json"
  py replay-webhook "$PR" >/dev/null
  RET=$(py return-link "$PR" | sed -n 's/^RET=//p' | sed -E 's#^https?://[^/]+#http://localhost:'"$PORT"'#')
  curl -fsS "$RET" | grep -q -i -E "pagad|paid" || fail "the return page does not say paid"
  echo "   return page says paid"

  echo "== webhook lost: the 10-minute check pays the request"
  EP=$(py endpoint | sed -n 's/^ENDPOINT=//p')
  hook() { curl -fsS -o /dev/null -X PATCH -H "x-api-key: $KEY" -H 'content-type: application/json' --data "{\"isActive\": $1}" "$HOST_API/v1/webhooks/$EP"; }
  hook false
  PR2=$(py invoice | sed -n 's/^PR=//p')
  LINK2=$(py emailed-link "$PR2" | sed -n 's/^LINK=//p' | sed -E 's#^https?://[^/]+#http://localhost:'"$PORT"'#')
  CHECKOUT2=$(curl -s -o /dev/null -w '%{redirect_url}' "$LINK2")
  VEXPAY_E2E_API=$API node "$REPO/packages/vexpay/plugin-opencart/docker/pay-local.mjs" "$CHECKOUT2"
  py sweep-paid "$PR2" >/dev/null || { hook true; exit 1; }
  hook true
  echo "E2E OK (ERPNext v$V)"
}

getapp() {
  SRC=${VEXPAY_GETAPP_SRC:?set VEXPAY_GETAPP_SRC to a git URL or a local mirror clone}
  start
  if [ -d "$SRC" ]; then
    docker exec -u root "$NAME" bash -c 'rm -rf /tmp/mirror && mkdir /tmp/mirror'
    COPYFILE_DISABLE=1 tar --no-xattrs -C "$SRC" -cf - . | docker exec -i -u root "$NAME" tar -C /tmp/mirror -xf -
    docker exec -u root "$NAME" chown -R frappe /tmp/mirror
    SRC=/tmp/mirror
  fi
  b "bench get-app --skip-assets --branch version-$V payments" >/dev/null
  echo "== bench get-app $SRC"
  b "bench get-app --skip-assets $SRC"
  new_site "$SITE"
  b "bench --site $SITE install-app erpnext" >/dev/null
  b "bench --site $SITE install-app vexpay_erpnext"
  b "bench --site $SITE list-apps" | tee /dev/stderr | grep -q vexpay_erpnext || fail "not installed"
  echo "GETAPP OK (ERPNext v$V)"
}

case $STAGE in
  setup) setup ;;
  tests) tests ;;
  e2e) e2e ;;
  getapp) getapp ;;
  all) setup; tests; if [ -n "${VEXPAY_E2E_API:-}" ]; then e2e; fi ;;
  *) fail "unknown stage $STAGE" ;;
esac
