"""Model Switcher — one-click inference model switching for infer-p100.

Single self-contained Flask app (Python 3 + Flask only). Manages the three
inference models on the box: only one runs at a time; switch() stops the
current one, waits for its port to free, starts the target, and polls
/health until ready or the model's timeout.

Process handling (spec-critical subtlety):
  * q4e / flashnext are launched with setsid (new session / own process
    process group) so they survive the app restarting; stop = killpg of the tracked
    process group (SIGTERM, then SIGKILL after a grace). NEVER string
    matching (no pattern-search process killing anywhere).
  * qwen27b is a systemd user service (systemctl --user start/stop), not a
    child process.
"""

import json
import os
import signal
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, jsonify

STATE_DIR = Path.home() / ".model-switcher"
STATE_FILE = STATE_DIR / "state.json"

# Model registry (copied from README / task spec, verbatim commands).
MODELS = {
    "qwen27b": {
        "name": "Qwen3.8-27B",
        "kind": "systemd",  # systemctl --user start/stop llama-server
        "start": ["systemctl", "--user", "start", "llama-server"],
        "stop": ["systemctl", "--user", "stop", "llama-server"],
        "port": 1234,
        "health_path": "/health",
        "load_timeout_s": 180,
        "ctx": "128k",
        "model": "Qwen3.8-27B",
    },
    "q4e": {
        "name": "Qwen4-35B-A3B (q4e)",
        "kind": "process-group",
        "start": ["bash", "run.sh", "/data/qwen4-35b-q4e", "--port", "8080", "--host", "0.0.0.0"],
        "cwd": str(Path.home() / "Scream-P100"),
        "port": 8080,
        "health_path": "/health",
        "load_timeout_s": 360,
        "ctx": "768k",
        "model": "qwen4-35b-a3b-ud-q4_k_xl",
        # Conversation persistence (msw-09). The q4e engine saves its
        # per-conversation state (tokens, K/V, recurrent states) into
        # Q4E_STATE_DIR when it takes SIGTERM, and restores it when it starts
        # again — so switching away and back prefills only the tokens added in
        # between, instead of the whole context. Only this engine saves;
        # qwen27b and flashnext have no state_dir and are unchanged.
        "state_dir": str(Path.home() / ".model-switcher" / "state" / "q4e"),
        # 5s is not enough for a 768k-context conversation to reach the disk:
        # the engine needs the whole grace to write before stop() escalates to
        # SIGKILL (which would lose the save it was in the middle of).
        "stop_grace_s": 30,
    },
    "flashnext": {
        "name": "Flash-Next (UD-Q4_K_XL)",
        "kind": "process-group",
        "start": ["bash", "run.sh", "/data/flash-next", "--port", "8081", "--host", "0.0.0.0"],
        "cwd": str(Path.home() / "Scream-P100"),
        "port": 8081,
        "health_path": "/health",
        "load_timeout_s": 360,
        "ctx": "512k",
        "model": "qwen3.8-flash-next-ud-q4_k_xl",
    },
}


class StateStore:
    """JSON state file: current model, last switch time, switch history."""

    def __init__(self, path=STATE_FILE):
        self.path = Path(path)

    def load(self):
        if self.path.exists():
            return json.loads(self.path.read_text())
        return {"current": None, "last_switch": None, "history": []}

    def save(self, state):
        # Atomic: write a temp file in the same directory, then rename,
        # so a concurrent /api/status read never parses a torn file.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2))
        os.replace(tmp, self.path)


class ModelManager:
    """Stop-current -> wait-for-port-free -> start-target -> poll-health."""

    def __init__(self, store=None, health_check_fn=None,
                 wait_port_free_fn=None, poll_interval=2,
                 wait_vram_idle_fn=None):
        self.store = store or StateStore()
        self.health_check_fn = health_check_fn or self._http_health
        self.wait_port_free_fn = wait_port_free_fn or self._wait_for_port_free
        self.poll_interval = poll_interval
        self.wait_vram_idle_fn = wait_vram_idle_fn or self._wait_vram_idle
        # pid -> subprocess.Popen, for process-group models (tracked PID/pgid,
        # never string matching).
        self._procs = {}
        # In-progress switch: {"from": id, "to": id} or None. Guarded by _lock.
        self._switching = None
        self._lock = threading.Lock()

    # -- health / port helpers (seams, mocked in tests) --
    def _http_health(self, port, path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as r:
                return r.status == 200
        except Exception:
            return False

    def _raw_port_free(self, port):
        import socket
        s = socket.socket()
        s.settimeout(1)
        try:
            return s.connect_ex(("127.0.0.1", port)) != 0
        finally:
            s.close()

    def _wait_for_port_free(self, port, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._raw_port_free(port):
                return True
            time.sleep(self.poll_interval)
        return self._raw_port_free(port)

    def _wait_healthy(self, spec, timeout):
        """Poll /health until ready or timeout. Returns True when healthy."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.health_check_fn(spec["port"], spec["health_path"]):
                return True
            time.sleep(self.poll_interval)
        return self.health_check_fn(spec["port"], spec["health_path"])

    def _wait_vram_idle(self, timeout=180, threshold_mib=512):
        """Wait until every GPU reports memory.used < threshold_mib.

        The Strata engine closes its listening port before it finishes
        releasing VRAM, so waiting for the port alone is not enough —
        the target model would OOM on a still-tearing-down CUDA
        context. Poll nvidia-smi until all GPUs are idle, or timeout.

        Missing nvidia-smi / non-zero exit / unparseable output ->
        True (no GPU info means nothing to wait for; never fail a
        switch over a probe problem).
        """
        deadline = time.time() + timeout
        while True:
            try:
                result = subprocess.run(
                    ["nvidia-smi", "--query-gpu=memory.used",
                     "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=10,
                )
            except (OSError, subprocess.TimeoutExpired):
                return True
            if result.returncode != 0:
                return True
            try:
                used = [int(line.strip()) for line in result.stdout.splitlines()
                        if line.strip()]
            except ValueError:
                return True
            if not used:
                return True
            if all(u < threshold_mib for u in used):
                return True
            if time.time() >= deadline:
                return False
            time.sleep(self.poll_interval)

    def _log_path(self, model_id):
        """Per-model server log: ~/.model-switcher/<model>.log."""
        p = STATE_DIR / f"{model_id}.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    # -- stop / start --
    def stop(self, model_id):
        """Stop a running model. Returns True if stopped (or not running)."""
        spec = MODELS[model_id]
        if spec["kind"] == "systemd":
            result = subprocess.run(spec["stop"], capture_output=True, text=True)
            return result.returncode == 0
        proc = self._procs.pop(model_id, None)
        if proc is None:
            return True  # not launched by us / already stopped
        # Signal the WHOLE tracked process group (setsid => pgid == pid).
        # The SIGTERM grace is per-model: a process-group engine that has to
        # write its conversation state before exiting (q4e) declares the time
        # it needs, and everything else keeps the original 5s. SIGKILL stays
        # at 5s — it is the last resort, not a second wait.
        for sig, grace in ((signal.SIGTERM, spec.get("stop_grace_s", 5)),
                           (signal.SIGKILL, 5)):
            try:
                os.killpg(os.getpgid(proc.pid), sig)
            except (ProcessLookupError, PermissionError):
                return True
            try:
                proc.wait(timeout=grace)
                return True
            except subprocess.TimeoutExpired:
                continue
        return True

    def start(self, model_id):
        """Start a model. For process-group models: setsid + script."""
        spec = MODELS[model_id]
        if spec["kind"] == "systemd":
            result = subprocess.run(spec["start"], capture_output=True, text=True)
            return result.returncode == 0
        # The child's environment: a COPY, so a model's own variables (the
        # q4e engine's Q4E_STATE_DIR) never leak into this process or into a
        # sibling model. A model without a state_dir gets the plain inherited
        # environment, unchanged.
        env = dict(os.environ)
        if spec.get("state_dir"):
            env["Q4E_STATE_DIR"] = spec["state_dir"]
        proc = subprocess.Popen(
            spec["start"],
            cwd=spec.get("cwd"),
            stdout=open(self._log_path(model_id), "ab"),
            stderr=subprocess.STDOUT,
            start_new_session=True,  # setsid: own session/process group
            env=env,
        )
        self._procs[model_id] = proc
        return True

    def switch(self, target):
        """Stop current -> wait port free -> start target -> poll health."""
        if target not in MODELS:
            return {"error": f"unknown model: {target}", "success": False}
        state = self.store.load()
        current = state.get("current")
        if current == target:
            return {"success": True, "current": current, "already": True}

        with self._lock:
            if self._switching is not None:
                return {"success": False, "current": current,
                        "error": "switch already in progress"}
            self._switching = {"from": current, "to": target}
        try:
            # Stop EVERY other model, not just the tracked current: a model can be
            # running without being tracked (qwen27b auto-starts via systemd on
            # reboot, or one was started by hand), and a leftover would hold VRAM and
            # make the target OOM.
            for mid, spec in MODELS.items():
                if mid == target:
                    continue
                _ = self.stop(mid)
                if not self.wait_port_free_fn(spec["port"]):
                    # Consistent rule: both failure paths report before
                    # any state mutation, so `current` stays as it was.
                    error = (
                        f"could not free port {spec['port']} "
                        f"({mid} still listening — try restarting the app "
                        f"or stopping {mid} manually)"
                    )
                    return {"success": False, "current": current, "error": error}

            # Port-free is not enough: Strata closes its port before it
            # finishes releasing VRAM, so wait until the GPUs are idle
            # before loading the target (CUDA-context teardown lag).
            if not self.wait_vram_idle_fn():
                return {"success": False, "current": current,
                        "error": "VRAM did not free in time — a previous model is still tearing down"}

            ok = self.start(target)
            spec = MODELS[target]
            if not ok or not self._wait_healthy(spec, spec["load_timeout_s"]):
                # Consistent rule (same as above): report without
                # mutating `current` — the caller can retry or inspect.
                error = f"{target} did not become healthy in time"
                return {"success": False, "current": current, "error": error}

            now = datetime.now(timezone.utc).isoformat()
            state["current"] = target
            state["last_switch"] = now
            state["history"].append({"model": target, "at": now})
            self.store.save(state)
            return {"success": True, "current": target}
        finally:
            with self._lock:
                self._switching = None

    def status(self):
        """{current, health, switching, models: {id: {name, port, ctx, status}}}."""
        state = self.store.load()
        current = state.get("current")
        with self._lock:
            switching = self._switching
        models = {}
        for mid, spec in MODELS.items():
            if switching and switching["from"] == mid:
                st = "Switching Out"
            elif switching and switching["to"] == mid:
                st = "Switching In"
            elif mid == current:
                healthy = self.health_check_fn(spec["port"], spec["health_path"])
                st = "running" if healthy else "loading"
            else:
                # Distinct ports (1234/8080/8081): a non-current, non-switching
                # model can only be "stopped".
                st = "stopped"
            models[mid] = {
                "name": spec["name"], "port": spec["port"], "ctx": spec["ctx"],
                "model": spec["model"], "status": st,
            }
        # Top-level health reuses the per-model value computed above
        # (no second probe of the current port).
        health = None
        if current:
            health = "healthy" if models[current]["status"] == "running" else "loading"
        return {"current": current, "health": health, "switching": switching, "models": models}


app = Flask(__name__)
manager = ModelManager()


@app.get("/api/status")
def api_status():
    return jsonify(manager.status())


@app.post("/api/switch/<model_id>")
def api_switch(model_id):
    return jsonify(manager.switch(model_id))


@app.get("/")
def index():
    return INDEX_HTML


INDEX_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Model Switcher</title>
<style>body{font-family:sans-serif;max-width:900px;margin:2em auto}
.card{border:1px solid #ccc;border-radius:8px;padding:1em;margin:.5em 0}
.current{border-color:green;background:#e8f5e9}
.badge{float:right;padding:.2em .6em;border-radius:4px;background:#eee}
button{padding:.4em 1.2em} #msg{margin-top:1em}</style></head>
<body><h1>Model Switcher (infer-p100)</h1><div id="cards"></div><div id="msg"></div>
<script>
let switchStart=null;
async function poll(){
  const r=await fetch('/api/status'); const s=await r.json();
  const switching=!!s.switching || switchStart!==null;
  document.getElementById('cards').innerHTML=Object.entries(s.models).map(([id,m])=>{
    const busy=switching || id===s.current;
    const btn=busy?'':`<button onclick="sw('${id}')">Switch to ${m.name}</button>`;
    return `<div class="card ${id===s.current?'current':''}">
      <b>${m.name} @ ${m.ctx}</b> <span class="badge">${m.status}</span>
      <div>${id} &middot; port ${m.port} &middot; model ${m.model}</div>${btn}</div>`;}).join('');
  if(switchStart){const e=Math.floor((Date.now()-switchStart)/1000);
    document.getElementById('msg').textContent='switching… '+Math.floor(e/60)+'m '+(e%60)+'s';}
}
async function sw(id){
  if(switchStart!==null) return;  // busy: ignore double-clicks immediately
  switchStart=Date.now(); poll(); // disable buttons immediately, not at next poll
  try{
    const r=await fetch('/api/switch/'+id,{method:'POST'}); const s=await r.json();
    document.getElementById('msg').textContent=s.success?'Switched to '+s.current:s.error;
  }catch(e){
    document.getElementById('msg').textContent='Switch request failed: '+e;
  }finally{
    switchStart=null; poll();
  }
}
poll(); setInterval(poll,5000);
</script></body></html>"""


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=9000, threaded=True)
