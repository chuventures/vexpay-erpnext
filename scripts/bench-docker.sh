#!/usr/bin/env bash
# Runs this app's Frappe tests on a fresh ERPNext v15 bench in Docker: the same steps as the `bench`
# job in .github/workflows/ci.yml, for when GitHub Actions can't run.
#
#   scripts/bench-docker.sh           build the bench (about 10 minutes), install the apps, run the tests
#   scripts/bench-docker.sh tests     reuse the running bench: copy the app in again and rerun the tests
#   scripts/bench-docker.sh clean     remove the containers
#
# MariaDB 10.6 and two Redis share one network namespace, so 127.0.0.1 works as on the CI runner.
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
STAGE="${1:-all}"
NAMES="vxe-mdb vxe-rc vxe-rq vxe-bench"

if [ "$STAGE" = clean ]; then docker rm -f $NAMES >/dev/null 2>&1 || true; echo "removed"; exit 0; fi

if [ "$STAGE" = all ]; then
  docker rm -f $NAMES >/dev/null 2>&1 || true
  docker run -d --name vxe-mdb -e MYSQL_ROOT_PASSWORD=root mariadb:10.6 >/dev/null
  docker run -d --name vxe-rc --network container:vxe-mdb redis:7-alpine redis-server --port 13000 >/dev/null
  docker run -d --name vxe-rq --network container:vxe-mdb redis:7-alpine redis-server --port 11000 >/dev/null
  docker run -d --name vxe-bench --network container:vxe-mdb -v "$APP_DIR:/src:ro" node:18-bookworm sleep infinity >/dev/null
  docker exec vxe-bench bash -lc '
    set -euo pipefail
    apt-get update -qq && apt-get install -y -qq python3-venv python3-dev git mariadb-client pkg-config build-essential cron rsync >/dev/null
    useradd -m runner
    mkdir /home/runner/workspace && rsync -a --exclude .git --exclude __pycache__ /src/ /home/runner/workspace/
    chown -R runner /home/runner/workspace'
  docker exec -u runner vxe-bench bash -lc '
    set -euo pipefail
    python3 -m venv ~/venv && . ~/venv/bin/activate
    cd ~/workspace && git init -q && git add -A && git -c user.name=x -c user.email=x@example.com commit -qm wip
    pip install -q frappe-bench
    bench init --frappe-branch version-15 --skip-redis-config-generation --skip-assets --python "$(which python)" ~/frappe-bench
    for i in $(seq 1 30); do mysqladmin --host 127.0.0.1 -u root -proot ping >/dev/null 2>&1 && break; sleep 2; done
    mysql --host 127.0.0.1 -u root -proot -e "SET GLOBAL character_set_server = '"'"'utf8mb4'"'"'; SET GLOBAL collation_server = '"'"'utf8mb4_unicode_ci'"'"'"
    cd ~/frappe-bench
    bench get-app --branch version-15 --skip-assets erpnext
    bench get-app --branch version-15 --skip-assets payments
    bench get-app --skip-assets vexpay_erpnext ~/workspace
    bench setup requirements --dev
    export CI=Yes
    bench new-site --db-root-password root --admin-password admin test_site
    bench --site test_site install-app erpnext
    bench --site test_site install-app payments
    bench --site test_site install-app vexpay_erpnext'
fi

if [ "$STAGE" = tests ]; then
  docker exec -u root vxe-bench bash -lc 'rsync -a --delete --exclude .git --exclude __pycache__ /src/ /home/runner/frappe-bench/apps/vexpay_erpnext/ && chown -R runner /home/runner/frappe-bench/apps/vexpay_erpnext'
fi

docker exec -u runner vxe-bench bash -lc '
  set -euo pipefail
  . ~/venv/bin/activate && cd ~/frappe-bench
  export CI=Yes TYPE=server
  bench --site test_site set-config allow_tests true
  bench --site test_site run-tests --app vexpay_erpnext'
