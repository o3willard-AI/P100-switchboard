# wi-psb-01: Config-driven model registry

Assignee: Mark. Repo: `o3willard-AI/P100-switchboard` (main). Decomposition task 1.

## Preamble

P100 Switchboard is a CLI-first switcher for a dual-P100 inference box (two
Tesla P100 16 GB = 32 GB VRAM). One model runs at a time; the switcher stops
the current one and starts the target, polling its health endpoint. Today the
model registry is a hardcoded Python dict (`MODELS`) in `app.py`. This task
moves it to a YAML config file so a fresh box can define its own models without
touching code.

The three models the switcher manages:

- `qwen27b`: Qwen3.8-27B dense, served by `llama-server` (a systemd user
  service).
- `q4e`: Qwen4-35B-A3B MoE, served by our patched engine via a `run.sh` process
  group (KV-cache persistent).
- `flashnext`: Flash-Next 125B, served via a `run.sh` process group.

Repo layout: `app.py` (the Flask app + ModelManager), `tests/test_switch.py`
(pytest), `requirements.txt` (Flask), `README.md`, `docs/` (planning + backlog).
The authoritative schema + exact values are in
`docs/planning/generalize-spec-decomposition.md` section 1.1.

Build/test: `python3 -m pytest tests/ -q` (the whole suite must pass).

Commit identity: `o3willard-AI <stephen.blankenship@gmail.com>`.

Clone/auth: clone the repo with a clean URL; authenticate pushes with the
GitHub PAT in your local `otk.txt` (never a token-in-URL).

## Initiation

Mark, you have no prior context on this repo. Implement the change end to end,
satisfy the DONE gate below, and paste the PR URL as your final message.

## Pull to head FIRST

```
git fetch origin && git checkout main && git pull --ff-only origin main
git checkout -b wi-psb-01
```

Never work on an existing or stale branch.

## The task

1. Add `models.yaml` at the repo root defining the three models, using the
   schema in `docs/planning/generalize-spec-decomposition.md` section 1.1.
   Exact values:

   ```yaml
   paths:
     scream_p100: "~/Scream-P100"
     data_root: "/data"

   models:
     qwen27b:
       name: "Qwen3.8-27B (Q5_K_M)"
       kind: systemd
       start: ["systemctl", "--user", "start", "llama-server"]
       stop:  ["systemctl", "--user", "stop", "llama-server"]
       port: 1234
       health_path: "/health"
       load_timeout_s: 90
     q4e:
       name: "Qwen4-35B-A3B (q4e)"
       kind: process-group
       start: ["bash", "run.sh", "{data_root}/qwen4-35b-q4e", "--port", "8080", "--host", "0.0.0.0"]
       stop: null
       port: 8080
       health_path: "/health"
       load_timeout_s: 360
       state_dir: "~/.switchboard/state/q4e"
       stop_grace_s: 30
     flashnext:
       name: "Flash-Next 125B (UD-Q4_K_XL)"
       kind: process-group
       start: ["bash", "run.sh", "{data_root}/flash-next", "--port", "8081", "--host", "0.0.0.0"]
       stop: null
       port: 8081
       health_path: "/health"
       load_timeout_s: 360
   ```

2. Refactor `app.py` to load the registry from `models.yaml` instead of the
   hardcoded `MODELS` dict. Preserve every behavior that already works:

   - the `switch()` order: stop current, wait for its port to free, wait for GPU
     VRAM to fall below the idle threshold (512 MiB; skip the wait if
     `nvidia-smi` is missing or errors), start target, poll `/health` until
     ready or `load_timeout_s`.
   - `kind: systemd` models run their `start`/`stop` argv as given.
   - `kind: process-group` models launch via `setsid` (own process group) and
     stop via `killpg` of the tracked group: SIGTERM, then SIGKILL after
     `stop_grace_s` (default 5 when absent).
   - `state_dir` (process-group only) is passed as `Q4E_STATE_DIR` in that
     model's child env only; a model without `state_dir` gets the plain
     inherited env (so the var never leaks into a sibling model).
   - the JSON state store and per-model logs.

3. Resolve `{data_root}` and `{paths.*}` through one small resolver so no
   absolute path is hardcoded in `app.py`.

4. Use the generalized runtime name `~/.switchboard/` in the repo (state file
   `~/.switchboard/state.json`, per-model log `~/.switchboard/<id>.log`,
   `state_dir` `~/.switchboard/state/q4e`). Do NOT touch the deployed
   `infer-p100` box or its existing `~/.model-switcher/` state.

5. Update `tests/test_switch.py` to cover the config-driven registry: the three
   models load from YAML, `{data_root}` resolves, `state_dir` reaches q4e's
   child env only, a process-group model without `stop_grace_s` falls back to 5,
   and a missing/bad `models.yaml` fails with a clear error.

6. Do not add any dependency beyond what `requirements.txt` already has
   (PyYAML is the one new exception, if you use it — record it and why).

## DONE gate

- `models.yaml` defines the three models with the schema above.
- `app.py` loads them; no hardcoded `MODELS` dict remains.
- `python3 -m pytest tests/ -q` is green.
- Paste the PR URL as your final message.
