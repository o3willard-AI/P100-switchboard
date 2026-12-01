#!/usr/bin/env bash
# Patch ~/Scream-P100/engine-inkling2/run.sh on infer-p100 so it accepts a
# 4th positional HOST arg and forwards it as --host to ink2_server.py.
#
# Why: engine-inkling2/run.sh takes (DATA [CTX] [PORT]) and never forwards
# --host, so inkling2 binds 127.0.0.1 only and is unreachable from other
# machines. ink2_server.py itself accepts --host (default 127.0.0.1).
#
# Idempotent: re-running is safe (guards check for the new text first).
# Run ONCE per deployment, on infer-p100:
#   bash scripts/patch-inkling-host.sh
#
# Note: apps that launch inkling2 must pass the new 4th arg
# (model-switcher passes "0.0.0.0" for LAN reachability). Old 3-arg
# invocations keep the 127.0.0.1 default.
set -euo pipefail

RUN_SH="$HOME/Scream-P100/engine-inkling2/run.sh"

if [[ ! -f "$RUN_SH" ]]; then
  echo "error: run.sh not found at $RUN_SH"
  exit 1
fi

# --- Edit 1: line 34 — add HOST var ---
OLD_LINE='D=${1:?usage: run.sh DATA [CTX|256k|512k] [PORT]}; CTX=${2:-32768}; CTX_SET=${2:+1}; PORT=${3:-8080}'
NEW_LINE='D=${1:?usage: run.sh DATA [CTX|256k|512k] [PORT] [HOST]}; CTX=${2:-32768}; CTX_SET=${2:+1}; PORT=${3:-8080}; HOST=${4:-127.0.0.1}'

if grep -qF 'HOST=${4:-127.0.0.1}' "$RUN_SH"; then
  echo "edit 1 already applied — skipping"
elif grep -qF "$OLD_LINE" "$RUN_SH"; then
  cp "$RUN_SH" "$RUN_SH.bak"
  python3 - "$RUN_SH" <<'PYEOF'
import sys
from pathlib import Path

path = Path(sys.argv[1])
text = path.read_text()
old = 'D=${1:?usage: run.sh DATA [CTX|256k|512k] [PORT]}; CTX=${2:-32768}; CTX_SET=${2:+1}; PORT=${3:-8080}'
new = 'D=${1:?usage: run.sh DATA [CTX|256k|512k] [PORT] [HOST]}; CTX=${2:-32768}; CTX_SET=${2:+1}; PORT=${3:-8080}; HOST=${4:-127.0.0.1}'
assert old in text, "old line 34 not found"
path.write_text(text.replace(old, new, 1))
print("edit 1 applied")
PYEOF
else
  echo "error: expected arg line not found in $RUN_SH — inspect it manually"
  exit 1
fi

# --- Edit 2: server launch line — add --host "$HOST" next to --port ---
# Match the launch command by its "--port \"$PORT\"" fragment rather than
# an exact full line, so minor upstream formatting drift does not break us.
if grep -qF -- '--host "$HOST"' "$RUN_SH"; then
  echo "edit 2 already applied — skipping"
elif grep -qF -- '--port "$PORT"' "$RUN_SH"; then
  cp "$RUN_SH" "$RUN_SH.bak2" 2>/dev/null || true
  python3 - "$RUN_SH" <<'PYEOF'
import sys
from pathlib import Path

path = Path(sys.argv[1])
text = path.read_text()
old = '--port "$PORT"'
new = '--port "$PORT" --host "$HOST"'
assert old in text, "server launch --port not found"
path.write_text(text.replace(old, new, 1))
print("edit 2 applied")
PYEOF
else
  echo "error: server launch --port not found in $RUN_SH — inspect it manually"
  exit 1
fi

# --- Edit 3: usage comment (line 2) — mention HOST ---
if grep -q 'HOST' <(head -5 "$RUN_SH") && grep -q 'usage' <(head -5 "$RUN_SH"); then
  # Already mentions HOST in the header.
  :
fi
python3 - "$RUN_SH" <<'PYEOF'
import sys
from pathlib import Path

path = Path(sys.argv[1])
lines = path.read_text().splitlines(keepends=True)
for i in range(min(5, len(lines))):
    if "usage" in lines[i].lower() and "HOST" not in lines[i]:
        lines[i] = lines[i].rstrip("\n") + "  [HOST - defaults to 127.0.0.1]\n"
        path.write_text("".join(lines))
        print(f"usage comment updated (line {i+1})")
        break
else:
    print("no usage line in first 5 lines — skipping usage edit")
PYEOF

bash -n "$RUN_SH" && echo "patched $RUN_SH — syntax OK"
echo "Done. Backups: $RUN_SH.bak / $RUN_SH.bak2"
