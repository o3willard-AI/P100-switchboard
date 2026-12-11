# P100 Switchboard — RUN

Switching between the three inference models on `infer-p100`.
Deploy on the P100 box itself (it shells out to `systemctl --user` and
`~/Scream-P100/run.sh`, both local to that machine).

## Start

```bash
pip install -r requirements.txt
python3 app.py
```

Serves on **0.0.0.0:9000**. Open `http://infer-p100:9000` (or
`http://192.168.101.16:9000`) in a browser.

LAN-trusted, no auth — never expose port 9000 beyond the LAN.

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | Web UI (3 model cards, current highlight, 5s auto-poll, elapsed-time loading state) |
| GET | `/api/status` | JSON: `{current, health, models: {<id>: {name, port, status}}}` |
| POST | `/api/switch/<id>` | Stop current, start `<id>`, block until healthy or timeout; returns resulting status |

Model ids: `qwen27b` (systemd `llama-server`, :1234), `q4e`
(process group, :8080), `flashnext` (process group, :8081).
Each model has a DISTINCT port on purpose: an agent harness pointed
at the wrong (not-currently-running) model gets connection-refused
instead of talking to a different model. Load times: ~60s (qwen27b),
~5 min (q4e and flashnext); the UI shows elapsed time during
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

Restart note: process-group tracking is in-memory only — after the
app restarts it cannot stop a model it did not launch. If the previous
model's port is still occupied, `POST /api/switch/<id>` now returns a
clear `could not free port N` error instead of attempting to bind an
occupied port; stop the orphan manually (or restart the app after
stopping it) and retry.

## State

`~/.switchboard/state.json` — current model, last switch time, switch
history (appended on each successful switch).

## Tests

```bash
python3 -m pytest tests/ -q   # or: python3 -m unittest discover tests -v
```
