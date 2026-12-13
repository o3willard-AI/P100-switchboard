# P100 Switchboard

A CLI-first switchboard for a dual-P100 inference box (two Tesla P100 16 GB =
32 GB VRAM). One model runs at a time; `switchboard` stops the current one and
starts the target, with stable exit codes so a shell script can drive it. A web
page does the same thing for a browser.

> **Support horizon: ~mid-2028.** The P100 (Pascal, `sm_60`) is architecturally
> end-of-life. CUDA 13 drops Pascal entirely — CUDA 12.9 is the last toolkit
> that targets it, and driver branch 580 is the final driver for pre-Turing GPUs
> (LTS through ~mid-2028). This project pins CUDA 12.x + driver 580 + Ubuntu
> 24.04; existing installs keep running after 580's LTS ends, but no new
> toolkits or drivers will target this hardware. A different card family is a
> different project.

## Requirements

- 2× NVIDIA Tesla P100 16 GB (Pascal, `sm_60`) = 32 GB VRAM.
- ≥ 58 GB RAM (the MoE path offloads inactive experts to RAM + SSD).
- Ubuntu 24.04.
- CUDA 12.x (12.4 recommended; 12.9 is the last that targets Pascal) + driver
  branch 580.
- `git`, `build-essential`, `g++-13` (and `g++-12` for CUDA 12.0–12.3).

## Install

`install.sh` takes a clean dual-P100 box from version control to a working
switchboard. Idempotent; every pin comes from `install-manifest.yaml`.

```bash
bash install.sh                 # sections 1-7 (prereq -> switcher)
bash install.sh --self-test     # + the model self-test (loads every model once)
bash install.sh --only prereq   # one section; --dry-run to see the plan
```

Sections, in order:

- `prereq` — checks the box (2× GPU ≥16 GB, ≥58 GB RAM, Ubuntu 24.04, CUDA
  12.x, driver 580, the build tools) and fails loud, never guessing.
- `deps` — clones the pinned checkouts (`Megla123/Scream-P100@bdb2f60`,
  `Kmic-68/llama.cpp@83a7f08`; Strata `@c62d5e3` is installed by `setup.sh`).
- `models` — upstream `setup.sh` for q4e and flash-next, the `--32g` split-engine
  build (with the SSD-anchor patch applied first), then the Strata stderr patch.
- `dense` — `llama-server` from the pinned fork (embedded web UI disabled — the
  switcher uses only its API) + the 27B GGUF + its unit, enabled for boot but
  **not** started (the switcher starts it on demand).
- `engine` — the q4e KV-persistence patch + rebuild.
- `profile` — `gen-profile.py` writes `exe` + `Q4E_STATE_DIR` into `profile.json`.
- `switcher` — requirements, `models.yaml`, the `switchboard` CLI symlink, and
  the `switchboard.service` unit.

The `--self-test` resets the q4e state dir and switches every model, then does
one q4e chat and asserts a `q4e-conv-2` save lands on switch-away. Options:
`--prefix DIR`, `--data-root`, `--runtime-root`, `--only`, `--skip`,
`--dry-run`, `--no-service`, `--allow-unverified-weights` (`--help` for all).

## CLI

The primary interface — plain text, one record per line, no colours.

```
switchboard list              # one line per model: id name kind port running|stopped
switchboard status            # current model, health, connect info, model states
switchboard switch <id>       # stop the current model, start <id>, wait for health
```

Exit codes: `0` switched (including "already current"), `1` unknown model id (or
a switch already in progress, or an unrecognised failure), `2` the previous
model would not free its port or VRAM, `3` the target did not become healthy
within its `load_timeout_s`, `4` usage error — `4` exists so a typo in a script
cannot be read as "port busy".

Symlink it onto your PATH (`ln -s "$PWD/switchboard" ~/.local/bin/`). It drives
the same `ModelManager` as the HTTP API, so the CLI and the web UI agree about
what is running, and the same `models.yaml` decides what exists. `list` reports
the concise `running|stopped` view (a current model that is still loading reads
`stopped` there); `status` shows the exact state.

`status`, and the tail of a successful `switch`, end with a `connect:` line: the
OpenAI-compatible endpoint plus the API model name — what a client (or an agent)
needs to use the current model:

```
current: q4e
health: healthy
connect: http://infer-p100:8080/v1/chat/completions (model: qwen4-35b-a3b-ud-q4_k_xl)
qwen27b  Qwen3.8-27B (Q5_K_M)          systemd        1234  stopped
q4e      Qwen4-35B-A3B (q4e)           process-group  8080  running
flashnext Flash-Next 125B (UD-Q4_K_XL)  process-group  8081  stopped
```

`connect: none` means nothing is running (or the current model has not passed
health yet). The host is `socket.gethostname()` — the models bind `0.0.0.0` and are
reached over the LAN. This replaced a `switching:` line: `switch` blocks for the
whole load, so nobody reads mid-switch state, and the endpoint is what an operator
actually wants out of `status`.

`switch` shows a work indicator while it blocks — on **stderr only, only when
stderr is a terminal**: a rotating frame plus `switching to <id> ... mm:ss`
(elapsed, updating every half second for the whole load). Every blocking wait in
the manager ticks it, so it keeps moving through the health poll, which is where
the minutes go — that poll still probes `/health` on its own `poll_interval`, the
pause between probes is what is sliced. Piped or redirected, the CLI writes no frames and no cursor
control: stdout and stderr stay one clean record per line for scripts.

## Models

| ID | Model | Served by | Port | Load |
|---|---|---|---|---|
| `qwen27b` | Qwen3.8-27B (dense, Q5_K_M) | `llama-server` (Kmic P100 fork, MTP spec-decode) | 1234 | ~60 s |
| `q4e` | Qwen4-35B-A3B (MoE, 3B active) | Scream-P100 q4e engine (KV-persistent) | 8080 | ~2–3 min |
| `flashnext` | Flash-Next 125B (UD-Q4_K_XL) | Scream-P100 split engine (SSD expert offload) | 8081 | ~5 min |

Distinct ports are deliberate: an agent harness pointed at the wrong
(not-currently-running) model gets connection-refused instead of silently
talking to a different model. `qwen27b` is a systemd user service; `q4e` and
`flashnext` are process groups. Every model binds `0.0.0.0`, LAN-trusted, no
auth — never expose beyond the LAN.

## Model registry

Which models exist is data, not code: `models.yaml` at the repo root. It
declares shared `paths` (`{data_root}`, `{scream_p100}`) and one entry per model
— `name`, `kind` (`systemd` | `process-group`), `start`/`stop` argv, `port`,
`health_path`, `load_timeout_s`, and optionally `state_dir` + `stop_grace_s` for
an engine that persists its conversations. One resolver substitutes the
`{path}` placeholders, so no model path is hardcoded in `app.py`. The file is
validated at startup: a missing file, a typo'd key, a bad `kind`, a port that
collides with another model, or a `state_dir` on a `systemd` model all stop the
app with the reason instead of half-loading. Point `SWITCHBOARD_CONFIG` at
another file to run a different box's registry.

## q4e conversation persistence (engine patch)

q4e can save its conversations (tokens, K/V, recurrent states, checkpoints,
pictures' places) to a folder and restore them on restart, so a model switched
back in reads only each conversation's new tokens. The engine change is carried
here as `patches/q4e-kv-persistence.patch`, a diff against `Megla123/Scream-P100`
at `bdb2f60`. `install.sh` applies it and rebuilds; by hand it is:

```bash
bash scripts/patch-q4e-kv-persistence.sh --build
```

Engine interface:

- `Q4E_STATE_DIR=<dir>` in the engine's environment: `QUIT`, the end of stdin
  and SIGTERM save there before exit, and startup restores from it. Give each
  model its own folder: a set saved by another model or engine layout is refused
  with an `ERROR` line (a clean start) and is never written over.
- `--restore <dir>` restores from another folder; `SAVEALL [DIR]` and
  `SAVE <slot> [DIR]` save on demand (reply `SAVED <n> <ms>`).
- An empty or absent folder is a clean start.
- Integrity: every file's size and SHA-256 is in its manifest (64 hex digits)
  and checked before any state is touched. Formats `q4e-state-2` / `q4e-conv-2`:
  a set of the older format (`-1`) is refused on restore and replaced by the
  next save (logged); a format the engine does not know is never written over.
- Tamper protection is opt-in: `Q4E_STATE_KEY_FILE=<file>` (at least 16 bytes,
  mode 600) makes every index and manifest carry an HMAC-SHA-256 under that key,
  and a set without it, with another key's, or changed since is refused. Without
  a key, SHA-256 only catches damage: whoever can write the state folder can
  write a set that comes back, so keep the folder the engine user's alone (0700).
- Pictures: a conversation's pictures are kept as their places
  (`images=cell:nx:ny,...` in its manifest; their K/V is saved with the rest).
  One with pictures is refused by an engine started without `--vision`.

Sizes and times on infer-p100: about 30 KB a position plus about 66 MB a
conversation; two ~6k-token conversations (683 MB) saved in 4.5 s and restored
in 3.7 s (SHA-256 at ~150 MB/s on this CPU). Per 64 K of context that is ~2 GB
— about 13 s on switch-off (save) and 11 s on switch-on (restore), CPU-bound by
the hash, not the disk.

Shutdown budget: the switcher's SIGTERM reaches the whole process group, so the
engine starts saving at once; Strata's own `QUIT` follows and, 20 s later, a
second SIGTERM, which ends the engine immediately. So a save has ~20 s (about
3 GB, roughly 90k saved positions); one cut off leaves the previous set intact.

`tests/q4e-persistence/` holds the checks used to verify the patch:
`gpu_roundtrip.py run1|run2|run3|run5|compare WORK` (same continuation greedy
and sampled, only the delta read, parked and checkpoint restores, another model
refused) and `pics_e2e.py WORK` (a picture conversation through Strata's
server); `make_model_b.py` makes a one-weight-changed model.

## Patches

This repo patches two upstream projects — "patch, don't fork".

### `build.sh --32g`: the engine-32g SSD anchors

`build.sh --32g` copies `engine/` into `build-32g/engine-32g` and runs the four
patch scripts in `engine-32g/` over that copy before compiling the split engine.
Upstream refactored the arena refill loop (the `FNX_ARENA_ALL` pool switch)
after `engine-32g/` was written, so two of the four scripts' patterns no longer
matched at `bdb2f60` and the build died. `patches/engine-32g-ssd.patch` refreshes
both anchors against the pinned sources; `scripts/patch-engine-32g-ssd.sh` is its
only applier; `install.sh`'s `models` section runs it before `build.sh --32g`
(idempotent). Only the anchors moved — the SSD-expert offload logic it injects
is byte-for-byte unchanged. The engine build also needs the toolkit and host
compiler to agree (CUDA 12.0–12.3 take gcc 12 at most, 12.4+ take 13), so
`install.sh` picks `CUDA=/usr/local/cuda-12.*` and the matching `HOSTCXX`.

### Strata: the engine's save/restore lines in the switcher's log

The q4e engine writes what it does with conversations (`restored from …`,
`… conversation(s) saved`, `ERROR … REFUSED`, an old-format set) to its stderr,
and `serve/server.py` sends that stderr to the log file the config names — not
to the server's stdout, which is the stream the switcher tee's into
`~/.switchboard/q4e.log`. So the one log an operator reads said nothing about
restores or saves. `patches/strata-engine-stderr.patch` adds
`serve/engine_status.py`, which follows that log file and re-states those lines
on the server's stdout behind the `[strata] ` marker. Strata is Python, so there
is nothing to rebuild; `install.sh` applies it after `setup.sh`. Only the
persistence lines are re-stated — the per-request summaries (the bulk of the
engine's stderr) are deliberately not matched.

## Architecture

- **Stack:** Python 3 + Flask + PyYAML (the registry is data now, not code) +
  one self-contained HTML page (no build step, no JS framework, no Docker).
- **App port:** `0.0.0.0:9000` — LAN-trusted, no auth (matches the inference-box
  convention; never expose it beyond the LAN).
- **ModelManager** (core): `switch(target)` = stop current → wait for its port
  to free → **wait for GPU VRAM to fall below the idle threshold** → start
  target → poll `/health` until ready or timeout. The VRAM wait exists because
  the Strata engine closes its listening port *before* it finishes releasing
  VRAM; starting the target on a freed port alone would OOM on the still-tearing-
  down CUDA context. VRAM idle = every GPU's `memory.used` (via `nvidia-smi`)
  below 512 MiB (configurable); if `nvidia-smi` is missing the wait is skipped.
- **Process handling:** process-group models launch via `setsid` (own process
  group) and stop via `killpg` of that group — SIGTERM, then SIGKILL after the
  model's `stop_grace_s` (default 5 s; q4e asks for 30 s because it writes its
  conversation state before exiting). No `pkill -f` string matching anywhere.
  Systemd models run their configured `start`/`stop` argv.
- **Launch records:** `~/.switchboard/procs.json` maps a model id to the pid of
  the process group `switchboard switch` started (the pid IS the pgid:
  `start_new_session=True`). The CLI is a fresh process per command, so this
  file — not a manager's memory — is how one invocation stops the group another
  one started. Written atomically; dropped once the group is gone; a pid whose
  process has exited counts as already stopped. Known limit, deliberately not
  closed: between the launcher exiting and a later read the pid can be reused —
  closing that needs pidfd/cgroup tracking.
- **State store:** `~/.switchboard/state.json` (current model, last switch time,
  history) + per-model logs `~/.switchboard/<id>.log` + each model's `state_dir`,
  all under `paths.state_root` (default `~/.switchboard`).

## API

- `GET /api/status` → `{current, health, models: {<id>: {name, port, status}}}`
- `POST /api/switch/<id>` → stops current, starts target, blocks until healthy or
  times out; returns the resulting status.
- `GET /` → the web UI.

## Web UI

The same switching, for a browser — a convenience, not the documented path.
Single page: model cards, current highlight, auto-poll every 5 s, and a loading
state during a switch (the Flash-Next load takes ~5 min — show elapsed time, not
a spinner that looks stuck).

## Scope boundaries (do NOT build)

- No auth, no multi-user, no Docker/K8s, no model download/management — `install.sh`
  handles the weights, and the models and their data directories already exist on
  the box after it runs.
- No inference — this app only starts/stops the existing servers; it never loads
  a model itself.
- No GPU monitoring beyond "is the health endpoint responding."
