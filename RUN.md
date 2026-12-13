# P100 Switchboard — RUN

Switching between the three inference models on `infer-p100`.
Deploy on the P100 box itself (it shells out to `systemctl --user` and
`~/Scream-P100/run.sh`, both local to that machine).

## Install on a fresh box

`install.sh` takes a clean dual-P100 box from version control to a working
switchboard. Idempotent (every step checks its own result first), and every pin
comes from `install-manifest.yaml`:

```bash
bash install.sh                 # sections 1-7 (prereq -> switcher)
bash install.sh --self-test     # + the model self-test (loads every model)
bash install.sh --only prereq   # one section; --dry-run to see the plan
```

Sections: `prereq` (2x P100 >=16 GB, >=58 GB RAM, Ubuntu 24.04, CUDA 12.x,
driver 580, g++-13), `deps` (the pinned checkouts), `models` (upstream
`setup.sh` for q4e + flash-next, then `patches/strata-engine-stderr.patch` on
the Strata checkout it installed, and `patches/engine-32g-ssd.patch` on the
Scream-P100 checkout before `build.sh --32g` builds the split engine), `dense` (llama-server from the pinned fork +
the 27B GGUF + its unit), `engine` (the q4e KV-persistence patch + rebuild),
`profile` (`gen-profile.py`), `switcher` (requirements, `models.yaml`, the CLI,
the unit), `selftest`. A missing prerequisite or a download that does not hash to
the manifest stops the run and says why; `--prefix DIR` puts the checkouts,
models and switcher elsewhere than `$HOME`.

## Start

```bash
pip install -r requirements.txt
python3 app.py
```

Serves on **0.0.0.0:9000**. Open `http://infer-p100:9000` (or
`http://192.0.2.16:9000`) in a browser.

LAN-trusted, no auth — never expose port 9000 beyond the LAN.

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | Web UI (3 model cards, current highlight, 5s auto-poll, elapsed-time loading state) |
| GET | `/api/status` | JSON: `{current, health, models: {<id>: {name, port, status}}}` |
| POST | `/api/switch/<id>` | Stop current, start `<id>`, block until healthy or timeout; returns resulting status |

## Switching from the shell

```
./switchboard list           # id name kind port running|stopped
./switchboard status         # current model, health, connect info, model states
./switchboard switch q4e     # stop the rest, start q4e, wait for /health
```

Exit codes: `0` ok (incl. already current), `1` unknown id / switch already in
progress, `2` port or VRAM would not free, `3` health timeout, `4` usage error.
Symlink it onto your PATH (`ln -s "$PWD/switchboard" ~/.local/bin/`) or call it
as `./switchboard`. It reads the same `models.yaml` as the service and prints
plain text only.

`status`, and the tail of a successful `switch`, end with a `connect:` line:

```
connect: http://infer-p100:8080/v1/chat/completions (model: qwen4-35b-a3b-ud-q4_k_xl)
```

That is the OpenAI-compatible endpoint plus the API model name (the registry's
`model` key) for the current model; `connect: none` when nothing runs. The host is
the box's own hostname, because the models bind `0.0.0.0`.

`switch` waits minutes with nothing on screen, so it prints a spinner on stderr —
a rotating frame, `switching to <id> ... mm:ss` (elapsed), redrawn every half
second, and cleared before the status output. Only when stderr is a TTY: a piped
run sees no frames and no cursor control, so scripts still get one record per line.
The half-second cadence comes from the manager, not the CLI: each wait pauses
between health probes in 0.5s slices and ticks the indicator on every slice, while
the probes themselves stay on `poll_interval`.

Process-group models are tracked across CLI invocations: `start()` records the
launched process group's pid in `~/.switchboard/procs.json`, and a later `switch`
reads it back and signals that group. A model started before tracking existed has
no record and needs one hand-stop (the CLI's hint says so). systemd models
(`qwen27b`) are unaffected.

Model ids: `qwen27b` (systemd `llama-server`, :1234), `q4e`
(process group, :8080), `flashnext` (process group, :8081).
Each model has a DISTINCT port on purpose: an agent harness pointed
at the wrong (not-currently-running) model gets connection-refused
instead of talking to a different model. Load times: ~60s (qwen27b),
~2-3 min (q4e), ~5 min (flashnext); the UI shows elapsed time during
a switch.

## Model registry

Which models exist is data, not code: `models.yaml` at the repo root.
It declares the shared `paths` (`{data_root}`, `{scream_p100}`) and one
entry per model — `name`, `kind` (`systemd` | `process-group`),
`start`/`stop` argv, `port`, `health_path`, `load_timeout_s`, and
optionally `state_dir` + `stop_grace_s` for an engine that persists
its conversations. Run with `SWITCHBOARD_CONFIG=/path/to/other.yaml`
to use a different registry. A registry that cannot be used (missing
file, bad YAML, unknown key, duplicate port, `state_dir` on a
`systemd` model, …) stops the app with the reason instead of
starting half-configured.

Per-model server logs are tee'd to
`~/.switchboard/<model>.log` (stdout+stderr) so a failed `run.sh`
has a visible reason.

If a model's port is still occupied (a model started by hand, or a launch from
before tracking existed), `switch` returns a clear `could not free port N` error
rather than attempting to bind an occupied port; stop the orphan and retry.

## State

`~/.switchboard/state.json` — current model, last switch time, switch
history (appended on each successful switch).

`~/.switchboard/procs.json` — `{model_id: pid}` for the process-group models the
CLI started, so a later `switch` can stop a group an earlier one launched (the pid
is the group's: `start_new_session=True`). Entries are removed once the group is
gone; a model started before this existed has none and needs one hand-stop.

## Tests

```bash
python3 -m pytest tests/ -q   # or: python3 -m unittest discover tests -v
```
