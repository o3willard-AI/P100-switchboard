#!/usr/bin/env bash
# Apply patches/q4e-kv-persistence.patch to ~/Scream-P100 on infer-p100: q4e
# saves its conversations (tokens, K/V, recurrent states, checkpoints) to a
# folder and restores them on restart, so a model switched back in reads only
# each conversation's new tokens instead of the whole context again.
#
# What the patch adds to the engine (engine-q4e/src):
#   - SAVEALL [DIR] / SAVE <slot> [DIR] protocol lines (reply: SAVED <n> <ms>)
#   - with Q4E_STATE_DIR set: QUIT, end of stdin and SIGTERM save before exit
#   - --restore DIR (or Q4E_STATE_DIR) restores at startup; empty/absent = clean start
#   - a model/layout fingerprint: a set from another model is refused, never written over
#   - SHA-256 file hashes; optional HMAC signing with Q4E_STATE_KEY_FILE
#   - each conversation's pictures' places (images=...), restored with it
#
# Base: Megla123/Scream-P100 at bdb2f60 ("Inkling 2: a reply the server cuts ...").
# On another base `git apply --check` fails and the patch must be ported. A
# checkout with the first patch (b475a16, on 20e8f0b) is such a checkout: move
# it to bdb2f60 first (and rerun upstream's setup.sh: run.sh and the profiles
# changed upstream).
#
# Idempotent: a checkout that already has the change (committed or not) is
# left alone. Run on infer-p100:
#   bash scripts/patch-q4e-kv-persistence.sh [--build]
# --build runs engine-q4e/build.sh afterwards (the engine must be rebuilt).
set -euo pipefail

REPO="${SCREAM_P100:-$HOME/Scream-P100}"
PATCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/patches/q4e-kv-persistence.patch"
BUILD=0
[[ "${1:-}" == "--build" ]] && BUILD=1

if [[ ! -e "$REPO/.git" || ! -d "$REPO/engine-q4e/src" ]]; then
  echo "error: no Scream-P100 checkout with engine-q4e at $REPO (set SCREAM_P100)"
  exit 1
fi
if [[ ! -f "$PATCH" ]]; then
  echo "error: patch not found at $PATCH"
  exit 1
fi

if git -C "$REPO" apply --reverse --check "$PATCH" 2>/dev/null; then
  echo "q4e KV persistence already applied in $REPO — skipping"
elif git -C "$REPO" apply --check "$PATCH" 2>/dev/null; then
  git -C "$REPO" apply "$PATCH"
  echo "q4e KV persistence applied to $REPO (working tree; not committed)"
else
  echo "error: the patch does not apply to $REPO at $(git -C "$REPO" rev-parse --short HEAD)."
  echo "       It was made against bdb2f60; this checkout has diverged, so the patch needs porting."
  git -C "$REPO" apply --check "$PATCH" || true
  exit 1
fi

if [[ $BUILD -eq 1 ]]; then
  (cd "$REPO/engine-q4e" && bash build.sh)
else
  echo "rebuild the engine: (cd $REPO/engine-q4e && bash build.sh)"
fi
