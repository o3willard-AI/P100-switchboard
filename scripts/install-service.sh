#!/usr/bin/env bash
# Install the persistent model-switcher user unit on infer-p100.
#
# Idempotent: safe to re-run (cp overwrites, daemon-reload + enable are
# no-ops when already installed). Run once per deployment:
#   bash scripts/install-service.sh
#
# After install, the switcher UI (:9000) starts on boot via the user
# instance (requires linger for the user, same as llama-server).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$REPO_DIR/systemd/model-switcher.service"
DEST="$HOME/.config/systemd/user/model-switcher.service"

if [[ ! -f "$SRC" ]]; then
  echo "error: unit file not found at $SRC"
  exit 1
fi

mkdir -p "$HOME/.config/systemd/user"
cp "$SRC" "$DEST"
echo "installed: $DEST"

systemctl --user daemon-reload
systemctl --user enable --now model-switcher

systemctl --user is-enabled model-switcher
systemctl --user is-active model-switcher
echo "Model Switcher service installed and running (http://infer-p100:9000)"
