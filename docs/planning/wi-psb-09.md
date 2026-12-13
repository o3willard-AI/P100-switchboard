# wi-psb-09: CLI connection info + a switch work indicator

Assignee: Mark. Repo: `o3willard-AI/P100-switchboard` (main). Follow-up from a
real-world use session on `infer-p100` (the box is now live and public).

PREAMBLE

Two UX problems, both in `cli.py`, reported by a live user:

1. `switchboard status` (and the tail of a successful switch) prints a
   `switching: none` line. That state is pointless to the CLI: `switchboard
   switch` BLOCKS (the cursor is locked for the whole load), so nobody is
   running `status` from a second terminal mid-switch to read it. What an end
   user or an agent actually needs is the connection information for the
   currently-loaded model, so they can paste it into their client config.

2. `switchboard switch <id>` blocks for minutes (model load) with a blank,
   locked cursor. That is the right behaviour, but it needs a work indicator —
   a spinner / elapsed-time like Node or an inference server prints while it is
   processing — so the operator can tell it is alive and how long it has been
   loading, not whether it is stuck.

PULL TO HEAD FIRST

git fetch origin && git checkout main && git pull --ff-only origin main
git checkout -b wi-psb-09

Never work on an existing or stale branch.

THE TASK

1. Connection info, not switching status.

   In `render_status` (cli.py), drop the `switching:` line and add a `connect:`
   line that gives a client everything it needs to use the CURRENT model:

   - the OpenAI-compatible base URL: `http://<host>:<port>/v1/chat/completions`
     — all three models speak OpenAI (`llama-server` and Strata both do);
   - the API model name (the `model` key in the registry, e.g.
     `qwen4-35b-a3b-ud-q4_k_xl`) — that is what the client's `model` field is;
   - `<host>` = `socket.gethostname()` (the box the CLI runs on), because the
     model binds `0.0.0.0` and is reached via the box's LAN name or IP;
   - when no model is running (or none is healthy), `connect: none`.

   The same `connect:` line must appear as the tail of a successful
   `switchboard switch` — so the operator gets the endpoint in the same breath
   as "switched". It must NOT appear for `switchboard list` (that stays the
   compact table).

2. A work indicator during `switch`.

   While `switchboard switch <id>` blocks, print a spinner on STDERR (stdout
   stays one-record-per-line for scripts): a rotating character plus
   `switching to <id> …` plus elapsed `mm:ss`, updating every ~0.5s for the
   whole load. Only when stderr is a TTY; when it is piped or not a terminal,
   print nothing extra (a script must not see spinner frames). The health poll
   is the long phase (~2-5 min for a load), so the spinner must keep updating
   through it.

3. Tests (tests/test_cli.py):
   - `status` and a successful `switch` both carry the `connect:` line with the
     right host, port and model name, and no `switching:` line;
   - a registry where the current model is not running yields `connect: none`;
   - the spinner writes nothing when stderr is not a TTY (stdout/stderr stay
     exactly one clean record per line);
   - no regression on the existing exit-code and `busy_hint` tests.

4. No new dependency; stdlib only (the spinner is `sys`/`time`/`itertools`).

DONE GATE

- `switchboard status` shows `connect: http://<host>:<port>/v1/chat/completions`
  (+ the API model name) for the loaded model, and `connect: none` when nothing
  runs — no `switching:` line.
- `switchboard switch q4e` on the box shows a live spinner on stderr during the
  load, then ends with the `connect:` line.
- `python3 -m pytest tests/ -q` is green, including the new CLI tests.
- Paste the PR URL as your final message.
