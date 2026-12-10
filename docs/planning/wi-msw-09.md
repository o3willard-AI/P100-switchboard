# wi-msw-09 — wire q4e KV-cache persistence into the model-switcher

STOP — READ THIS FIRST.
`GO wi-msw-09` means: read this whole file, implement it end-to-end, satisfy the
[DONE] gate below, and paste the PR URL as your final message. Do NOT merge, and
do NOT start any other feature.

## Initiation

Mark — you have no prior context on this repo, so here is the full background.
The task is self-contained; implement end-to-end and satisfy the [DONE] gate.

## Pull to head FIRST (mandatory)

```bash
git fetch origin && git checkout main && git pull --ff-only origin main
git checkout -b feat/q4e-state-dir
```
Cut the branch fresh from current `main`. Never work on an existing/stale branch.

## Project

`model-switcher` is a single-file Flask app (`app.py`) that runs **on the
infer-p100 box** (`192.168.101.16`) and switches between the inference models
there — only one model runs at a time (VRAM limit). Web UI on `:9000`, plus
`GET /api/status` and `POST /api/switch/<id>`.

- Repo: `o3willard-AI/model-switcher` (default branch `main`). Clone it, auth
  with your local `otk.txt` PAT.
- Layout: `app.py` (everything), `tests/test_switch.py` (pytest), `scripts/`,
  `systemd/model-switcher.service`, `README.md`, `RUN.md`.
- Run: `pip install -r requirements.txt && python3 app.py` (serves :9000).
- Test: `python -m pytest tests/test_switch.py -v`.

The `MODELS` registry (in `app.py`) has three entries:
- `qwen27b` — `kind: systemd` (`systemctl --user start/stop llama-server`), `:1234`.
- `q4e` — `kind: process-group`, `bash run.sh /data/qwen4-35b-q4e --port 8080 --host 0.0.0.0`, cwd `~/Scream-P100`, `:8080`.
- `flashnext` — `kind: process-group`, `bash run.sh /data/flash-next --port 8081 --host 0.0.0.0`, cwd `~/Scream-P100`, `:8081`.

`switch(target)` stops **every other** model, waits for its port to free, waits
for VRAM idle (`nvidia-smi`), starts the target (`setsid`), and polls `/health`.
`stop()` signals the tracked process group `SIGTERM` (grace 5s) then `SIGKILL`.
`start()` launches with `subprocess.Popen(..., start_new_session=True)`.

## Why this task exists

The `q4e` engine (Qwen4-35B-A3B, in `~/Scream-P100/engine-q4e`) now supports
**conversation persistence**: with the env var `Q4E_STATE_DIR` set, it saves its
conversations to disk on `SIGTERM` and restores them on startup — so a model
switched away and back reads only the new tokens, not the whole context. See
`docs/planning/claude-q4e-kv-persistence.md` and the engine PR (#7) for the
engine side. **Your job is the switcher side only** — do not touch the engine.

The engine already does save-on-SIGTERM and restore-on-startup when
`Q4E_STATE_DIR` is set. The switcher must set that variable for `q4e` and give
the engine enough time to finish saving before `SIGKILL`.

## The task

Edit `app.py` (and `tests/test_switch.py`) — nothing else:

1. **Give `q4e` a state dir and a save grace.** In `MODELS["q4e"]`, add:
   - `"state_dir": str(Path.home() / ".model-switcher" / "state" / "q4e")`
   - `"stop_grace_s": 30`
   (Leave `qwen27b` and `flashnext` unchanged — only the q4e engine saves.)

2. **`start()` must set the env var.** For a `process-group` model that has a
   `state_dir`, pass `Q4E_STATE_DIR` into the child's environment:
   ```python
   env = dict(os.environ)
   if spec.get("state_dir"):
       env["Q4E_STATE_DIR"] = spec["state_dir"]
   proc = subprocess.Popen(spec["start"], cwd=spec.get("cwd"),
       stdout=..., stderr=..., start_new_session=True, env=env)
   ```
   Do NOT clobber `os.environ` globally — only the child's copy.

3. **`stop()` must honour the per-model grace.** Replace the hardcoded 5s
   SIGTERM grace with `spec.get("stop_grace_s", 5)` (keep `SIGKILL` at 5s).
   This is what lets a large conversation finish saving before the kill.

4. **Tests.** In `tests/test_switch.py`, add coverage that:
   - a model WITH `state_dir` passes `Q4E_STATE_DIR` in the child env;
   - a model WITHOUT `state_dir` does not set it (backward compat);
   - `stop()` uses the configured `stop_grace_s` for the SIGTERM grace.
   Use the existing seams/mocks in the suite; do not invent new dependencies.

## Dependencies

No new dependency. `Q4E_STATE_DIR` is read by the engine, not by this app.

## [DONE] gate — all of these

1. `python -m pytest tests/test_switch.py -v` passes (existing + your new tests).
2. On the box (`infer-p100`), a `POST /api/switch/q4e` launches the engine with
   `Q4E_STATE_DIR` set (verify it in `~/.model-switcher/q4e.log` or the process
   env), and the engine logs that it restored/saved from that folder.
3. Switching away from `q4e` and back does not re-prefill the whole context —
   the engine's startup log shows it restored from the state dir (not a clean
   start).
4. `python3 app.py` still serves `/api/status` and the UI.

Paste the PR URL as your final message.
