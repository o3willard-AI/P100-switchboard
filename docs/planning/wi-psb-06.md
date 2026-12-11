# wi-psb-06: FU-2 — route the engine's save/restore stderr into the log

Assignee: Mark. Repo: `o3willard-AI/P100-switchboard` (main). Decomposition task 5.

## Preamble

P100 Switchboard is a CLI-first switcher for a dual-P100 inference box. The q4e
engine persists conversations (save/restore) and prints its persistence status
to **stderr** — lines like `restored from …`, `ERROR … REFUSED`, and
`… conversation(s) saved`. Those lines never reach
`~/.switchboard/q4e.log`, so an operator cannot tell from the normal log whether
a restore happened, whether a save was cut off, or whether an old-format set was
refused. This task routes that stderr into the log. (This is FU-2 from
`docs/backlog/deployment-follow-ups.md`.)

The launch chain that drops it:

1. The switcher's `ModelManager.start()` (in `app.py`) launches `run.sh` with
   `stdout=open(<log>, "ab")` and `stderr=subprocess.STDOUT` — so `run.sh`'s own
   output lands in the log.
2. `run.sh` `exec`s Strata's `serve/server.py` — its stdout/stderr inherit the
   log.
3. `serve/server.py` spawns the engine through `popen()` (line ~94) →
   `lifeline.popen(args, role, **kw)` (`serve/lifeline.py`). The engine talks
   the token protocol over **stdin/stdout**, and its *stderr* (where the
   save/restore lines go) is not routed into the server's stdout — so it is lost
   from the log.

Strata is the pinned checkout at `Niko1221/Strata @ c62d5e3` (it lives at
`<data>/strata-v0.2.9/` on the box — `install.sh` installs it via `setup.sh`).
Treat it exactly like we treat Scream-P100: patch it, don't fork it.

Repo layout: `app.py`, `cli.py`, `install.sh`, `install-manifest.yaml`,
`patches/` (holds `q4e-kv-persistence.patch`), `scripts/` (holds
`patch-q4e-kv-persistence.sh`, `gen-profile.py`, `install-service.sh`),
`systemd/`, `tests/`, `docs/`.

Build/test: `python3 -m pytest tests/ -q` must stay green.

Commit identity: `o3willard-AI <stephen.blankenship@gmail.com>`.

Clone/auth: clone with a clean URL; authenticate pushes with the GitHub PAT in
your local `otk.txt` (never a token-in-URL).

The reference box is `infer-p100` (192.168.101.16); the Strata checkout to read
is `/data/qwen4-35b-q4e/strata-v0.2.9/serve/`.

## Initiation

Mark, you have no prior context on this repo. Implement the fix end to end,
satisfy the DONE gate below, and paste the PR URL as your final message.

## Pull to head FIRST

```
git fetch origin && git checkout main && git pull --ff-only origin main
git checkout -b wi-psb-06
```

Never work on an existing or stale branch.

## The task

1. **Find the exact drop.** Read `serve/server.py` (`popen()` around line 94) and
   `serve/lifeline.py` (`popen()`) and identify precisely where the engine's
   stderr is decided. Do not guess — the fix must target the real spawn site.

2. **Route the engine's stderr into the log.** The cleanest fix is to make the
   engine's stderr flow into the server's stdout (which the switcher already
   tee's to `<log>`), so the save/restore lines appear in
   `~/.switchboard/q4e.log` alongside the `[strata] …` lines. If redirecting to
   stdout would corrupt the token protocol the server parses, instead open a
   dedicated `q4e-engine.log` (or similar) next to the server's log and note why
   — but prefer the stdout route if it is safe.

3. **Ship it as a patch, like the engine patch.** Add
   `patches/strata-engine-stderr.patch` (a diff against Strata `@ c62d5e3`) and
   `scripts/patch-strata-stderr.sh` that applies it idempotently (mirror the
   structure of `scripts/patch-q4e-kv-persistence.sh`: reverse-check → skip,
   check → apply, else a clear "port to this checkout" error). Wire it into
   `install.sh` so a fresh install applies it to the Strata checkout `setup.sh`
   installed.

4. **No new dependency.**

## DONE gate

- `patches/strata-engine-stderr.patch` + `scripts/patch-strata-stderr.sh` exist;
  the apply script is idempotent and fails with a clear message on a diverged
  checkout.
- `install.sh` applies the patch as part of the install.
- The patch routes the engine's stderr into the log (or a documented side log),
  and a unit-level check (if any can be written without a GPU) covers it.
- `python3 -m pytest tests/ -q` is green.
- Paste the PR URL as your final message.
