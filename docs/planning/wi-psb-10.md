# wi-psb-10: extend KV persistence to the 27B (llama-server slot save/restore)

Assignee: Mark. Repo: `o3willard-AI/P100-switchboard` (main). Follow-up from live
use on `infer-p100`.

PREAMBLE

KV-cache persistence is currently q4e-only: the q4e engine (Scream-P100) saves
its conversation state on switch-away and restores on switch-in through
`Q4E_STATE_DIR`. The other two models cold-start every switch. The 27B
(`qwen27b`, served by `llama-server`) is the one the OpenCode harness attaches
to, and its cold-start — a full re-prefill of the whole session — is the visible
pain.

`llama-server` already ships slot persistence, so this needs NO engine patch,
only switcher wiring. The mechanism (verified against the pinned kmic fork's own
unit test `tools/server/tests/unit/test_slot_save.py`):

- Start llama-server with `--slot-save-path <dir>` (a directory; this enables
  the "slots action" endpoint).
- Save a slot's KV: `POST /slots/0?action=save` body `{"filename":"slot0.bin"}`
  writes `<dir>/slot0.bin` and returns `n_saved`.
- Restore: `POST /slots/0?action=restore` body `{"filename":"slot0.bin"}` loads
  it and returns `n_restored`. After a restore, a prompt that shares the prefix
  only processes the delta (the upstream test shows `prompt_n` drop 21 -> 6 -> 1).
- The OpenAI-compatible `/v1/chat/completions` path uses slot 0, so the switcher
  saves/restores slot 0.

PULL TO HEAD FIRST

git fetch origin && git checkout main && git pull --ff-only origin main
git checkout -b wi-psb-10

Never work on an existing or stale branch.

THE TASK

1. Config: give `qwen27b` a `state_dir` (like `q4e` already has):
   `state_dir: "~/.switchboard/state/qwen27b"`. The config validator in `app.py`
   currently REJECTS `state_dir` on a `systemd` model ("only means something for
   process-group") — that rule must change: `state_dir` is now meaningful for
   BOTH kinds (for systemd it is the slot-save directory). Keep the existing
   process-group meaning untouched.

2. Start path: pass `--slot-save-path <state_dir>` to llama-server. The dense
   section of `install.sh` builds the `llama-server` systemd unit — add the flag
   there (and ensure the state dir is created). Do NOT hardcode the path; derive
   it from the model's `state_dir`.

3. Switch-away (stop): for a systemd model WITH a `state_dir`, BEFORE running
   `systemctl --user stop`, call `POST /slots/0?action=save` with
   `{"filename":"slot0.bin"}` against the model's port. The save is best-effort:
   a failure (server already down, no cache) is logged and the stop proceeds —
   never block a switch on a save failure.

4. Switch-in (start): after the model's health check passes, call
   `POST /slots/0?action=restore` with `{"filename":"slot0.bin"}`. A missing file
   (first-ever start) is a clean start — log it and continue. Restore is
   best-effort too; a restore failure must not fail the switch.

5. Leave the process-group path (`q4e`) exactly as it is: `Q4E_STATE_DIR` env,
   the engine saves on its own. Do NOT route q4e through the slots API.

6. Tests (extend `tests/test_switch.py` + `tests/test_cli.py`):
   - save-before-stop and restore-after-health fire for a systemd model WITH a
     `state_dir`;
   - no slots call for a systemd model WITHOUT `state_dir`, and none for
     process-group models;
   - a save/restore failure does not fail the switch;
   - a missing cache file is a clean start (no error);
   - inject the HTTP call as a seam (like `health_check_fn`) so no test needs a
     live server.

7. No new dependency (the slots call is a plain `urllib` POST, same as the
   health probe).

DONE GATE

- `switchboard switch qwen27b` starts llama-server with `--slot-save-path`, and
  switching AWAY from it writes `slot0.bin` to the state dir while switching BACK
  restores it (verify the `n_saved` / `n_restored` values in the box log).
- `python3 -m pytest tests/ -q` is green, including the new slots tests.
- Paste the PR URL as your final message.
