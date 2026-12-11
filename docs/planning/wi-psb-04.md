# wi-psb-04: CLI (`switchboard`)

Assignee: Mark. Repo: `o3willard-AI/P100-switchboard` (main). Decomposition task 2.

## Preamble

P100 Switchboard is a CLI-first switcher for a dual-P100 inference box (two
Tesla P100 16 GB = 32 GB VRAM). Task 1 (already merged) made the model registry
config-driven: `app.py` now loads `models.yaml` into a `ModelManager` whose
constructor takes injectable `models`, `state_dir`, `health_check_fn`,
`wait_port_free_fn`, and `wait_vram_idle_fn` (all used by the existing tests).
This task adds the command-line interface on top of that manager — the primary
interface of the generalized product (the web page stays, but the CLI is the
lowest common denominator every consumer can run).

The authoritative CLI spec is `docs/planning/generalize-spec-decomposition.md`
section 1.2.

Repo layout: `app.py` (the Flask app + `ModelManager` + `load_registry`),
`models.yaml`, `tests/test_switch.py` (pytest), `requirements.txt`
(Flask + PyYAML), `docs/`.

Build/test: `python3 -m pytest tests/ -q` (the whole suite must pass).

Commit identity: `o3willard-AI <stephen.blankenship@gmail.com>`.

Clone/auth: clone with a clean URL; authenticate pushes with the GitHub PAT in
your local `otk.txt` (never a token-in-URL).

## Initiation

Mark, you have no prior context on this repo (treat it that way even though you
wrote task 1 — a gateway restart may have wiped your session). Implement the CLI
end to end, satisfy the DONE gate below, and paste the PR URL as your final
message.

## Pull to head FIRST

```
git fetch origin && git checkout main && git pull --ff-only origin main
git checkout -b wi-psb-04
```

Never work on an existing or stale branch.

## The task

Add a `switchboard` command-line interface. It reuses the `ModelManager` and
`load_registry` from `app.py` (import them — do not duplicate the switching
logic). Plain-text output only: no colours, no TUI, parseable lines.

Subcommands:

- `switchboard list` — one line per model: `id  name  kind  port  running|stopped`
  (columns may be padded; do not emit colour codes).
- `switchboard status` — the current model, its health, and per-model status
  (mirror the `GET /api/status` payload, rendered as plain text).
- `switchboard switch <id>` — stop the current model, start `<id>`, block until
  it is healthy or its `load_timeout_s` elapses, then print the resulting status.

Exit codes (a shell script must be able to branch on these):

- `0` — the switch succeeded (including "already current", which is success).
- `1` — unknown model id.
- `2` — could not free the port (or VRAM did not free) — the previous model is
  still tearing down.
- `3` — the target did not become healthy in time.

Map the manager's result to the code using the `error` string it returns:

- `unknown model: …` → 1
- `could not free port …` / `VRAM did not free in time …` → 2
- `… did not become healthy in time` → 3
- `switch already in progress` → treat as a transient failure: print the
  message, exit 1.

Implementation notes:

- Make the CLI testable: a `main(argv)` (or equivalent) that the tests can call
  with a fake `ModelManager` — do not only expose `sys.exit` from the module
  top level.
- The existing `ModelManager` seams are enough: inject `models`, a fake
  `health_check_fn`, `wait_port_free_fn`, and `wait_vram_idle_fn` in the tests.
- Add tests covering: `list` and `status` output; `switch` success; and the
  three failure exit codes (unknown model → 1, port-blocked → 2, timeout → 3).
- No new dependency: use `argparse` from the standard library.

## DONE gate

- `switchboard list`, `status`, and `switch <id>` work against the config-driven
  manager; output is plain text.
- The four exit codes (0/1/2/3) map correctly from the manager's results.
- `python3 -m pytest tests/ -q` is green, including the new CLI tests.
- Paste the PR URL as your final message.
