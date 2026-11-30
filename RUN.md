# Model Switcher — RUN

One-click switching between the three inference models on `infer-p100`.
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

Model ids: `qwen27b` (systemd `llama-server`, :1234), `inkling2`
(process group, :8080), `flashnext` (process group, :8081).
Each model has a DISTINCT port on purpose: an agent harness pointed
at the wrong (not-currently-running) model gets connection-refused
instead of talking to a different model. Load times: ~60s (qwen27b),
~30s (inkling2), ~5 min (flashnext); the UI shows elapsed time during
a switch.

Per-model server logs are tee'd to
`~/.model-switcher/<model>.log` (stdout+stderr) so a failed `run.sh`
has a visible reason.

Restart note: process-group tracking is in-memory only — after the
app restarts it cannot stop a model it did not launch. If the previous
model's port is still occupied, `POST /api/switch/<id>` now returns a
clear `could not free port N` error instead of attempting to bind an
occupied port; stop the orphan manually (or restart the app after
stopping it) and retry.

## State

`~/.model-switcher/state.json` — current model, last switch time, switch
history (appended on each successful switch).

## Tests

```bash
python3 -m pytest tests/ -q   # or: python3 -m unittest discover tests -v
```
