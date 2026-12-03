#!/usr/bin/env bash
# This release has no Paper modules, web changes or existing-service restarts.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOST="root@173.199.122.23"
KEY="$HOME/.ssh/polymtrade_vultr_ed25519"
SSH=(ssh -o IdentityAgent=none -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 -i "$KEY" "$HOST")
SCP=(scp -o IdentityAgent=none -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 -i "$KEY")
RELEASE="$(date -u +%Y%m%dT%H%M%SZ)-$(git -C "$ROOT" rev-parse --short HEAD)"
TEMP="$(mktemp -d "${TMPDIR:-/tmp}/ant-watch-deploy.XXXXXX")"
trap 'rm -rf -- "$TEMP"' EXIT
tar --no-xattrs --no-mac-metadata -czf "$TEMP/watch.tar.gz" -C "$ROOT" \
  multiedge/__init__.py multiedge/watch_only.py multiedge/market.py multiedge/engine.py \
  multiedge/config.py multiedge/edges.py multiedge/indicators.py multiedge/structure_v2.py \
  multiedge/trailing.py multiedge/forward_calendar.py multiedge/scan_status.py \
  watchlists/ANT.json tests/test_watch_only.py deploy/multiedge-watch.service deploy/multiedge-watch.timer
"${SSH[@]}" "install -d -m 0700 /opt/multiedge-watch/.stage-$RELEASE"
"${SCP[@]}" "$TEMP/watch.tar.gz" "$HOST:/opt/multiedge-watch/.stage-$RELEASE/watch.tar.gz"
"${SSH[@]}" bash -s -- "$RELEASE" <<'REMOTE'
set -Eeuo pipefail
release_name="$1"
[[ "$release_name" =~ ^[0-9]{8}T[0-9]{6}Z-[a-f0-9]+$ ]] || exit 2
root=/opt/multiedge-watch
state=/var/lib/multiedge-watch
release="$root/releases/$release_name"
stage="$root/.stage-$release_name"
previous=""
if [ -e "$root/current" ]; then previous="$(readlink -f "$root/current")"; fi
python="$(readlink -f /opt/multiedge/current)/.venv/bin/python"
test -x "$python"
getent passwd multiedge-watch >/dev/null || useradd --system --user-group --home-dir "$state" --shell /usr/sbin/nologin multiedge-watch
install -d -m 0755 "$root/releases" "$release"
install -d -o multiedge-watch -g multiedge-watch -m 0700 "$state"
tar -xzf "$stage/watch.tar.gz" -C "$release"
ln -s "$(dirname "$(dirname "$python")")" "$release/.venv"
chown -R root:root "$release"
chmod -R a+rX "$release"
cd "$release"
runuser -u multiedge-watch -- env PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
  "$release/.venv/bin/python" -m pytest tests/test_watch_only.py -q -p no:cacheprovider
runuser -u multiedge-watch -- env PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
  "$release/.venv/bin/python" -m multiedge.watch_only register --state-dir "$state" --config watchlists/ANT.json
runuser -u multiedge-watch -- env PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
  "$release/.venv/bin/python" -m multiedge.watch_only check --state-dir "$state"
systemd-analyze calendar 'Mon..Fri *-*-* 18:45:00 America/New_York'
systemd-analyze calendar 'Mon..Fri *-*-* 19:15:00 America/New_York'
install -d -m 0700 "$release/previous-units"
for unit in multiedge-watch.service multiedge-watch.timer; do
  if [ -f "/etc/systemd/system/$unit" ]; then cp -p "/etc/systemd/system/$unit" "$release/previous-units/$unit"; fi
done
was_active=0
systemctl is-active --quiet multiedge-watch.timer && was_active=1
was_enabled=0
systemctl is-enabled --quiet multiedge-watch.timer && was_enabled=1
rollback() {
  status=$?
  trap - EXIT
  set +e
  systemctl stop multiedge-watch.timer
  systemctl stop multiedge-watch.service
  if [ -n "$previous" ]; then ln -sfn "$previous" "$root/current"; else rm -f "$root/current"; fi
  for unit in multiedge-watch.service multiedge-watch.timer; do
    if [ -f "$release/previous-units/$unit" ]; then cp -p "$release/previous-units/$unit" "/etc/systemd/system/$unit"; else rm -f "/etc/systemd/system/$unit"; fi
  done
  systemctl daemon-reload
  if [ "$was_enabled" = 0 ]; then systemctl disable multiedge-watch.timer; fi
  if [ "$was_active" = 1 ]; then systemctl start multiedge-watch.timer; fi
  exit "$status"
}
trap rollback EXIT
install -m 0644 deploy/multiedge-watch.service /etc/systemd/system/multiedge-watch.service
install -m 0644 deploy/multiedge-watch.timer /etc/systemd/system/multiedge-watch.timer
ln -sfn "$release" "$root/current"
systemctl daemon-reload
systemctl start multiedge-watch.service
systemctl enable --now multiedge-watch.timer
systemctl is-active --quiet multiedge-watch.timer
test "$(systemctl show multiedge-watch.service -p Result --value)" = success
trap - EXIT
rm -rf -- "$stage"
readlink -f "$root/current"
systemctl show multiedge-watch.timer -p ActiveState -p NextElapseUSecRealtime
systemctl show multiedge-watch.service -p Result -p MemoryPeak
REMOTE
