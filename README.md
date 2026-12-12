# P100 Switchboard

A switchboard for switching between the three local inference models on
`infer-p100` (192.168.101.16, 2× Tesla P100 = 32GB VRAM) from a browser. One
model runs at a time; this app stops the current one and starts the target.

> **Support horizon: ~mid-2028.** The P100 (Pascal, `sm_60`) is
> architecturally end-of-life. CUDA 13 drops Pascal entirely — CUDA 12.9 is the
> last toolkit that targets it, and driver branch 580 is the final driver for
> pre-Turing GPUs (LTS through ~mid-2028). This project pins CUDA 12.x + driver
> 580 + Ubuntu 24.04; existing installs keep running after 580's LTS ends, but
> no new toolkits or drivers will target this hardware. A different card family
> is a different project.

## Why

The 3060 Strata box is being kept powered off to save electricity. The P100 box
hosts three models — but only one fits in VRAM at a time. The `switchboard`
CLI makes switching one command instead of a manual `systemctl stop` / `kill` /
`bash run.sh` sequence; the web page does the same thing for a browser.

## The three models

| ID | Model | Start | Stop | Port | Health | Load time |
|---|---|---|---|---|---|---|
| `qwen27b` | Qwen3.8-27B (Kmic fork, `--reasoning off`) | `systemctl --user start llama-server` | `systemctl --user stop llama-server` | 1234 | `/health` | ~60s |
| `q4e` | Qwen4-35B-A3B (q4e) @ 768k | `bash run.sh /data/qwen4-35b-q4e --port 8080 --host 0.0.0.0` | kill its process group | 8080 | `/health` | ~5 min |
| `flashnext` | Flash-Next (UD-Q4_K_XL, 32G Coder) | `bash run.sh /data/flash-next --port 8081` | kill its process group | 8081 | `/health` | ~5 min |

Both `run.sh` scripts live in `~/Scream-P100` and must be launched from that
directory (the registry declares it as `paths.scream_p100`, which is also the
default working directory for a process-group model). **Every model serves on a
DISTINCT port** — `qwen27b`:1234, `q4e`:8080, `flashnext`:8081. This is deliberate: each agent harness points
at one fixed port, so if the wrong model is loaded (or you forgot to switch), the
harness gets a *connection-refused* error instead of silently talking to the
wrong model. `qwen27b` is a systemd user service; the other two are foreground
processes.

## LAN reachability

Every model binds `0.0.0.0` (LAN-trusted, no auth — same convention as the
switcher's own :9000, never expose beyond the LAN):

- `qwen27b` (`llama-server.service`): already `--host 0.0.0.0` — no change.
- `flashnext`: `run.sh` already accepts `--host`; the registry passes
  `--host 0.0.0.0`.
- `inkling2`: `engine-inkling2/run.sh` does NOT forward `--host` (it takes
  positional args only), so the registry alone cannot fix it. Run this
  **once per deployment** on infer-p100 to patch the local `run.sh`:

  ```bash
  bash scripts/patch-inkling-host.sh
  ```

  It idempotently adds a 4th `HOST` positional (default `127.0.0.1`,
  preserving old 3-arg invocations) and forwards `--host "$HOST"` to
  `ink2_server.py`. The switcher passes `0.0.0.0` as that arg. The patch
  script lives in this repo; the patched `run.sh` itself stays on the box
  (third-party fork).

## q4e conversation persistence (engine patch)

q4e can save its conversations (tokens, K/V, recurrent states, checkpoints,
pictures' places) to a folder and restore them on restart, so a model switched
back in reads only each conversation's new tokens. The engine change is carried
here as `patches/q4e-kv-persistence.patch`, a diff against `Megla123/Scream-P100`
at `bdb2f60` (two commits on infer-p100: `b25134c`, `5329cab`). Apply it **once
per deployment** on a checkout at `bdb2f60` and rebuild:

```bash
bash scripts/patch-q4e-kv-persistence.sh --build
```

Engine interface:

- `Q4E_STATE_DIR=<dir>` in the engine's environment: `QUIT`, the end of stdin
  and SIGTERM save there before exit, and startup restores from it. Give
  each model its own folder: a set saved by another model or engine layout is
  refused with an `ERROR` line (a clean start) and is never written over.
- `--restore <dir>` restores from another folder; `SAVEALL [DIR]` and
  `SAVE <slot> [DIR]` save on demand (reply `SAVED <n> <ms>`).
- An empty or absent folder is a clean start.
- Integrity: every file's size and SHA-256 is in its manifest (64 hex digits)
  and checked before any state is touched. Formats `q4e-state-2` /
  `q4e-conv-2`: a set of the older format (`-1`, the first patch) is refused
  on restore and replaced by the next save (logged); a format the engine does
  not know is never written over.
- Tamper protection is opt-in: `Q4E_STATE_KEY_FILE=<file>` (at least 16
  bytes, mode 600) makes every index and manifest carry an HMAC-SHA-256 under
  that key, and a set without it, with another key's, or changed since is
  refused. Without a key, SHA-256 only catches damage: whoever can write the
  state folder can write a set that comes back, so keep the folder the engine
  user's alone (0700).
- Pictures: a conversation's pictures are kept as their places
  (`images=cell:nx:ny,...` in its manifest; their K/V is saved with the
  rest). One with pictures is refused by an engine started without `--vision`.

Sizes and times on infer-p100: about 30 KB a position plus about 66 MB a
conversation; two ~6k-token conversations (683 MB) saved in 4.5 s and
restored in 3.7 s (SHA-256 at ~150 MB/s on this CPU; the first patch's
64-bit hash took 2.0 s / 1.1 s).

Shutdown budget: the switcher's SIGTERM reaches the whole process group, so
the engine starts saving at once; Strata's own `QUIT` follows and, 20 s
later, a second SIGTERM, which ends the engine immediately. So a save has
~20 s (about 3 GB, roughly 90k saved positions in total at the speed above);
one cut off leaves the previous set intact.

`tests/q4e-persistence/` holds the checks used to verify the patch:
`gpu_roundtrip.py run1|run2|run3|run5|compare WORK` (with `Q4E_TEST_DATA` the
setup folder: same continuation greedy and sampled, only the delta read,
parked and checkpoint restores, another model refused) and `pics_e2e.py WORK`
(a picture conversation through Strata's server, saved and restored);
`make_model_b.py` makes a one-weight-changed model.

## build.sh --32g: the engine-32g SSD patch

`build.sh --32g` copies `engine/` into `build-32g/engine-32g` and runs the four patch scripts in
`engine-32g/` over that copy before it compiles the split engine. Upstream refactored the engine's
arena refill loop (the `FNX_ARENA_ALL` pool switch) after `engine-32g/` was written, so two of the
four scripts' patterns no longer matched the sources at `bdb2f60`: the build died in `ssd_patch.py`
(`engine.cu: 0 matches, want 1`) with a second stale pattern (`ssd3f_patch.py`) hidden behind the
first. `patches/engine-32g-ssd.patch` refreshes both anchors against the pinned sources,
`scripts/patch-engine-32g-ssd.sh` is its only applier, and `install.sh`'s `models` section runs it
before `build.sh --32g` (idempotent: it skips a checkout that already carries the refresh).

Two things it changes deliberately, both because `arena_set` now walks every pool:

- the `ssd_patch.py` anchor moved above the loop (to the `epd` table copy), so the patch no longer
  re-states upstream's `const int i = out[(size_t) (arena_all_ ? n - 1 - k : k)]` line — the refactor
  survives the patch instead of being reverted by it;
- `ssd3f_patch.py`'s block binds the loop's own `p` instead of declaring `const int p =
  ec.arena_pool;`, which would shadow it and write the wrong pool's pages under `FNX_ARENA_ALL`, and
  sits one indent level deeper. The SSD logic itself is unchanged.

The engine build also needs the toolkit and host compiler to agree: `build.sh` refuses a host compiler
newer than the toolkit accepts (CUDA 12.0-12.3 take gcc 12 at most, 12.4+ take 13), so `install.sh`
picks `CUDA=/usr/local/cuda-12.*` and the matching `HOSTCXX` rather than always the newest g++.

## Strata patch: the engine's save/restore lines in the switcher's log

The q4e engine writes what it does with conversations (`restored from …`,
`… conversation(s) saved`, `ERROR … REFUSED`, an old-format set) to its **stderr**,
and `serve/server.py` sends that stderr to the log file the config names — not to
the server's stdout, which is the stream the switcher tee's into
`~/.switchboard/q4e.log`. So the one log an operator reads said nothing about
restores or saves at all. `patches/strata-engine-stderr.patch` adds
`serve/engine_status.py`, which follows that log file and re-states those lines on
the server's stdout behind the `[strata] ` marker (the same shape as
`narrate_start` and the opt-in `echo_requests`). Apply it once per deployment, on
a checkout at `c62d5e3`; Strata is Python, so there is nothing to rebuild:

```bash
bash scripts/patch-strata-stderr.sh /data/qwen4-35b-q4e/strata-v0.2.9
```

The engine's stdin/stdout token protocol is not touched: this reads a file and
writes to the server's own stdout. Only the persistence lines are re-stated — the
engine's stderr also carries one summary per request (679 of the 1159 lines of a
measured log) and the start narrative, which are already on stdout. The split
engine's `conversation cache: …` lines (flash-next) are a different mechanism and
are not matched.

## Persistent service (systemd user unit)

The switcher runs as a persistent user unit (not a transient
`systemd-run` unit), so it survives a cold boot of infer-p100. Install
**once per deployment** on the box:

```bash
bash scripts/install-service.sh
```

This renders `systemd/switchboard.service` into
`~/.config/systemd/user/switchboard.service` (WorkingDirectory pointed at this
checkout, `ExecStart=<python3> app.py`, and `SWITCHBOARD_CONFIG` when the
registry lives outside the checkout), runs `systemctl --user daemon-reload`, and
`systemctl --user enable --now switchboard`. Idempotent — re-running is safe.
It is the unit's only renderer: `install.sh` calls it. Uses `/usr/bin/python3`
(Flask is preinstalled there; no venv, no pip installs). The unit only serves
the UI — it does NOT auto-start any model.

On a box that still runs the old name, install the new unit first and then
retire the old one (the installer prints the reminder):

```bash
systemctl --user disable --now model-switcher   # after :9000 answers
```

A fresh box does not need this section by hand: `bash install.sh` runs it (see
RUN.md). The script is the whole path — prerequisites, pinned deps, both
Scream-P100 models, `llama-server`, the engine patch, `profile.json` and this
unit — and `bash install.sh --self-test` proves it by switching every model.

### Reboot behavior

After a cold boot: Qwen comes up automatically (`llama-server.service`
is enabled and lingered), and the switcher UI (:9000) comes up
automatically. q4e and Flash-Next stay **stopped** until someone
clicks a switch in the UI (loading a Strata model is a deliberate,
VRAM-heavy action).

### Follow-up / not yet done

Auto-restoring the last-used model on boot is **not implemented**. The
state store knows which model was `current` at shutdown, but restoring
it must reconcile with Qwen's `llama-server` auto-starting on its own
(VRAM would be claimed twice). Deliberately left out; revisit once the
Qwen auto-start vs. restore-ordering question is decided.

## Architecture

- **Stack:** Python 3 + Flask + a single self-contained HTML page (no build step,
  no JS framework, no Docker). Dependencies: Flask, plus PyYAML — the model
  registry is data now, not code (see below).
- **App port:** `0.0.0.0:9000` — LAN-trusted, no auth (matches the inference-box
  convention; never expose it beyond the LAN).
- **ModelManager** (core): `switch(target)` = stop current → wait for its port to
  free → **wait for GPU VRAM to fall below the idle threshold** → start target →
  poll `/health` until ready or timeout. `status()` reports which model is up and healthy.
  The VRAM wait exists because the Strata engine closes its listening port
  *before* it finishes releasing VRAM; starting the target on a freed port
  alone would OOM on the still-tearing-down CUDA context. VRAM idle = every
  GPU's `memory.used` (via `nvidia-smi`) below 512 MiB (configurable). If
  `nvidia-smi` is missing or errors, the wait is skipped (fail-open).
- **Model registry:** `models.yaml` at the app root — model ids, names, argv,
  ports, health path, load timeout, and (for an engine that can persist its
  conversations) `state_dir` + `stop_grace_s`. Paths are declared once under
  `paths` and referenced as `{data_root}`/`{scream_p100}`; one resolver
  substitutes them, so no model path is hardcoded in `app.py`. The file is
  validated at startup: a missing file, a typo'd key, a bad `kind`, a port
  that collides with another model, or a `state_dir` on a `systemd` model all
  stop the app with the reason instead of half-loading. Point
  `SWITCHBOARD_CONFIG` at another file to run a different box's registry.
- **Process handling (the important subtlety):** q4e and Flash-Next are
  launched with `setsid` (new session / own process group) so they survive the
  app restarting; on stop, signal the whole process group (`killpg`), SIGTERM
  first then SIGKILL after that model's `stop_grace_s` (default 5s; q4e asks
  for 30s because it writes its conversation state before exiting). Do NOT rely on `pkill -f` string
  matching — kill the tracked process group. Qwen uses `systemctl --user`
  start/stop (it is managed by systemd, not a child process).
- **State store:** a JSON file (`~/.switchboard/state.json`) recording the
  current model, last switch time, and switch history. Per-model server logs
  (`~/.switchboard/<id>.log`) and each model's `state_dir` live under the same
  runtime directory (`paths.state_root`, default `~/.switchboard`).
- **Launch records:** `~/.switchboard/procs.json` maps a model id to the pid of
  the process group `switchboard switch` started for it (the pid IS the pgid:
  `start_new_session=True`). The CLI is a fresh process per command, so this file
  — not a manager's memory — is how one invocation stops the group another one
  started. Written atomically; the record is dropped when the group is gone, and a
  pid whose process has exited counts as already stopped. A launch from before
  tracking existed has no record and still needs one hand-stop (the CLI's hint
  says so). Known limit: between the launcher exiting and a later read the pid can
  be reused, so a stop could in principle signal a stranger's group — closing that
  needs pidfd/cgroup tracking, deliberately out of scope here.

## CLI (`switchboard`)

The primary interface — every consumer can run it, and the exit codes make it
scriptable. Plain text, one record per line, no colours.

```
switchboard list              # one line per model: id name kind port running|stopped
switchboard status            # current model, health, per-model status
switchboard switch <id>       # stop the current model, start <id>, wait for health
```

Exit codes: `0` switched (including "already current"), `1` unknown model id (or
a switch already in progress, or an unrecognised failure), `2` the previous
model would not free its port or its VRAM, `3` the target did not become healthy
within its `load_timeout_s`, `4` usage error. `4` exists so that a typo in a
script cannot be read as "port busy".

Install it by putting the repo's `switchboard` on your PATH — it is a plain
script and a symlink is fine, e.g. `ln -s "$PWD/switchboard" ~/.local/bin/`:

```
ln -s "$(pwd)/switchboard" ~/.local/bin/switchboard
switchboard switch q4e && curl -s localhost:8080/v1/models
```

The CLI drives the same `ModelManager` as the HTTP API, so both agree about what
is running and the same `models.yaml` decides what exists. Two behaviours worth
knowing:

- `list` reports the concise binary view (`running|stopped`). A current model
  that is still loading counts as `stopped` there — `status` shows the exact
  state (`loading`, `Switching In`, …).
- A process-group model is stopped by signalling the process group it was
  *started in*, so only the process that started it can stop it. The web service
  is long-lived and keeps that handle; every CLI invocation is a fresh process,
  so **a process-group model started by one `switchboard switch` cannot be
  stopped by the next one**: that switch stops at exit `2` (the hint names the
  model, the port and its log; the pid is in the log's first line context and in
  the process group it leads). systemd units are unaffected — `systemctl` stops
  `qwen27b` whoever started it.

> **Not yet handled:** cross-process stop. Persisting the started pid (so any
> switchboard process can stop the model) is a `ModelManager` change, tracked
> separately from the registry/CLI work.

## API

- `GET /api/status` → `{current, health, models: {<id>: {name, port, status}}}`
- `POST /api/switch/<id>` → stops current, starts target, blocks until healthy or
  times out; returns the resulting status.
- `GET /` → the web UI.

## Web UI

The same switching, for a browser — a convenience, not the documented path.
Single page: three model cards (name, status badge, one-click switch button),
current-model highlight, auto-poll `/api/status` every 5s, and a loading state
during a switch (the Flash-Next load takes ~5 min — show "loading…" with the
elapsed time, not a spinner that looks stuck).

## Decomposition (implementation order)

1. **Model registry** — `models.yaml`: each model's id, name, start command,
   stop mechanism (`systemctl` vs `process-group`), port, health path, load
   timeout, and optional persistence (`state_dir`, `stop_grace_s`).
2. **Process manager** — launch via `setsid`, stop via `killpg`, and a
   health-poll loop with per-model timeout.
3. **State store** — read/write the JSON state file.
4. **Flask API** — `/api/status` and `/api/switch/<id>` wired to the manager.
5. **Web UI** — the single HTML page with cards, status, and switch buttons.

All five are one cohesive deliverable (~250 lines). The `[DONE]` gate: the app
runs on `infer-p100`, lists all three models, switches between them, and the
target model passes its own `/health` check after each switch.

## Scope boundaries (do NOT build)

- No auth, no multi-user, no Docker/K8s, no model download/management — the
  models and their data directories already exist on the box.
- No inference — this app only starts/stops the existing servers; it never loads
  a model itself.
- No GPU monitoring beyond "is the health endpoint responding."
