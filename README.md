# Model Switcher

A minimal Python web app to switch between the three local inference models on
`infer-p100` (192.168.101.16, 2× Tesla P100 = 32GB VRAM) from a browser. One
model runs at a time; this app stops the current one and starts the target.

## Why

The 3060 Strata box is being kept powered off to save electricity. The P100 box
hosts three models — but only one fits in VRAM at a time. This app makes
switching between them a one-click operation instead of a manual
`systemctl stop` / `kill` / `bash run.sh` sequence.

## The three models

| ID | Model | Start | Stop | Port | Health | Load time |
|---|---|---|---|---|---|---|
| `qwen27b` | Qwen3.8-27B (Kmic fork, `--reasoning off`) | `systemctl --user start llama-server` | `systemctl --user stop llama-server` | 1234 | `/health` | ~60s |
| `inkling2` | Inkling 2 Mini @ 256k | `bash engine-inkling2/run.sh /data/inkling2 256k` | kill its process group | 8080 | `/health` | ~30s |
| `flashnext` | Flash-Next (UD-Q4_K_XL, 32G Coder) | `bash run.sh /data/flash-next --port 8081` | kill its process group | 8081 | `/health` | ~5 min |

Both `run.sh` scripts live in `~/Scream-P100` and must be launched from that
directory. **Every model serves on a DISTINCT port** — `qwen27b`:1234,
`inkling2`:8080, `flashnext`:8081. This is deliberate: each agent harness points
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

q4e can save its conversations (tokens, K/V, recurrent states, checkpoints)
to a folder and restore them on restart, so a model switched back in reads
only each conversation's new tokens. The engine change is carried here as
`patches/q4e-kv-persistence.patch` (against `Scream-P100` at `20e8f0b`); apply
it **once per deployment** on infer-p100 and rebuild:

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

Sizes: about 30 KB a position plus about 66 MB a conversation; on infer-p100
two ~6k-token conversations saved (683 MB) in 2.0 s and restored in 1.1 s.
Strata gives the engine 20 s after `QUIT` before SIGTERM; a killed save
leaves the previous set intact.

The switcher does not set `Q4E_STATE_DIR` yet (orchestration is a separate
change). `tests/q4e-persistence/` holds the GPU round-trip used to verify the
patch (`gpu_roundtrip.py run1..run5|compare WORK`; `make_model_b.py` makes the
one-weight-changed model for the refusal check).

## Persistent service (systemd user unit)

The switcher runs as a persistent user unit (not a transient
`systemd-run` unit), so it survives a cold boot of infer-p100. Install
**once per deployment** on the box:

```bash
bash scripts/install-service.sh
```

This copies `systemd/model-switcher.service` to
`~/.config/systemd/user/`, runs `systemctl --user daemon-reload`, and
`systemctl --user enable --now model-switcher`. Idempotent — re-running
is safe. Uses `/usr/bin/python3` (Flask is preinstalled there; no venv,
no pip installs). The unit only serves the UI — it does NOT auto-start
any model.

### Reboot behavior

After a cold boot: Qwen comes up automatically (`llama-server.service`
is enabled and lingered), and the switcher UI (:9000) comes up
automatically. Inkling and Flash-Next stay **stopped** until someone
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
  no JS framework, no Docker). Only new dependency is Flask.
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
- **Process handling (the important subtlety):** Inkling and Flash-Next are
  launched with `setsid` (new session / own process group) so they survive the
  app restarting; on stop, signal the whole process group (`killpg`), SIGTERM
  first then SIGKILL after a short grace. Do NOT rely on `pkill -f` string
  matching — kill the tracked process group. Qwen uses `systemctl --user`
  start/stop (it is managed by systemd, not a child process).
- **State store:** a JSON file (e.g. `~/.model-switcher/state.json`) recording
  the current model, last switch time, and switch history.

## API

- `GET /api/status` → `{current, health, models: {<id>: {name, port, status}}}`
- `POST /api/switch/<id>` → stops current, starts target, blocks until healthy or
  times out; returns the resulting status.
- `GET /` → the web UI.

## Web UI

Single page: three model cards (name, status badge, one-click switch button),
current-model highlight, auto-poll `/api/status` every 5s, and a loading state
during a switch (the Flash-Next load takes ~5 min — show "loading…" with the
elapsed time, not a spinner that looks stuck).

## Decomposition (implementation order)

1. **Model registry** — a data structure holding each model's id, name, start
   command, stop mechanism (`systemctl` vs `process-group`), port, health path,
   and load timeout.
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
