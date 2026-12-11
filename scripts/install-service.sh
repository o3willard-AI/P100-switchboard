#!/usr/bin/env bash
# Install the persistent switchboard user unit (the switcher's web UI on :9000).
#
# This script is the unit's only renderer: `install.sh` calls it, and a
# deployment can call it by hand.
#   bash scripts/install-service.sh
#   PYTHON=/path/to/python bash scripts/install-service.sh
#   SWITCHBOARD_CONFIG=/path/to/models.yaml bash scripts/install-service.sh
#
# Idempotent: safe to re-run (the unit is rewritten, daemon-reload and enable
# are no-ops when already installed). After install the UI starts on boot via
# the user instance (requires linger for the user, same as llama-server).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$REPO_DIR/systemd/switchboard.service"
DEST="$HOME/.config/systemd/user/switchboard.service"
PYTHON="${PYTHON:-/usr/bin/python3}"
rendered="$(mktemp)"
trap 'rm -f "$rendered"' EXIT

if [[ ! -f "$SRC" ]]; then
  echo "error: unit file not found at $SRC" >&2
  exit 1
fi

# WorkingDirectory must be this checkout (the unit ships %h/switchboard, which
# is only right for a repo cloned there).
sed "s|^WorkingDirectory=.*|WorkingDirectory=$REPO_DIR|" "$SRC" > "$rendered"
if grep -q '^ExecStart=.*app\.py' "$rendered"; then
  sed -i "s|^ExecStart=.*|ExecStart=$PYTHON app.py|" "$rendered"
fi
# app.py reads models.yaml next to itself unless SWITCHBOARD_CONFIG says where;
# only an install whose registry lives elsewhere needs this.
if [[ -n "${SWITCHBOARD_CONFIG:-}" ]]; then
  sed -i "/^\[Service\]$/a Environment=SWITCHBOARD_CONFIG=$SWITCHBOARD_CONFIG" "$rendered"
fi

mkdir -p "$HOME/.config/systemd/user"
install -m 0644 "$rendered" "$DEST"
echo "installed: $DEST (WorkingDirectory=$REPO_DIR, ExecStart=$PYTHON app.py${SWITCHBOARD_CONFIG:+, SWITCHBOARD_CONFIG=$SWITCHBOARD_CONFIG})"

systemctl --user daemon-reload
systemctl --user enable --now switchboard

if systemctl --user list-unit-files 'model-switcher.service' >/dev/null 2>&1 &&
   systemctl --user list-unit-files 'model-switcher.service' | grep -q model-switcher; then
  echo "note: the old model-switcher.service is still installed on this box;" >&2
  echo "      retire it once the new UI answers: systemctl --user disable --now model-switcher" >&2
fi

systemctl --user is-enabled switchboard
systemctl --user is-active switchboard
echo "Switchboard service installed and running (http://$(hostname):9000)"
