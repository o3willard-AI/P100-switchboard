"""P100 Switchboard — model switching for infer-p100.

Single self-contained Flask app (Python 3 + Flask + PyYAML). Manages the
inference models on the box: only one runs at a time; switch() stops the
current one, waits for its port to free and the GPUs to go idle, starts the
target, and polls /health until ready or that model's timeout.

Which models exist, how they start, their ports, their timeouts and whether
they persist conversations are NOT defined here: they come from models.yaml at
the app root (point SWITCHBOARD_CONFIG at another file to use that instead), so
a fresh box describes its own models without touching code.

Process handling (spec-critical subtlety):
  * process-group models are launched with setsid (new session / own process
    group) so they survive the app restarting; stop = killpg of the tracked
    process group (SIGTERM, then SIGKILL after the model's stop_grace_s).
    NEVER string matching (no pattern-search process killing anywhere).
  * systemd models run their configured start/stop argv (a user unit) and are
    never spawned as a child process.
  * a process-group model's cwd defaults to paths.scream_p100, where its
    relative run.sh lives; an explicit `cwd` in the config wins.

Runtime state lives under ~/.switchboard/ (state.json, <id>.log, and each
model's state_dir) — see STATE_DIR, or `paths.state_root` in the config.
"""

import json
import os
import re
import signal
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import yaml
from flask import Flask, jsonify


class ConfigError(Exception):
    """The model registry cannot be used. The message says why, and where."""


KINDS = ("systemd", "process-group")
REQUIRED_MODEL_KEYS = ("name", "kind", "start", "port", "load_timeout_s")
KNOWN_MODEL_KEYS = REQUIRED_MODEL_KEYS + (
    "stop", "health_path", "ctx", "model", "cwd", "state_dir", "stop_grace_s",
)
DEFAULT_HEALTH_PATH = "/health"
DEFAULT_STOP_GRACE_S = 5
DEFAULT_STATE_ROOT = "~/.switchboard"
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def resolve_value(value, paths):
    """Substitute {data_root} / {paths.*} through the one resolver.

    An unknown placeholder raises instead of staying literal: a typo must fail
    here, not reach subprocess as `{data_rooot}/model`.
    """
    def replace(match):
        key = match.group(1)
        if key not in paths:
            raise ConfigError(
                f"unknown path placeholder {{{key}}} — declared paths: "
                f"{', '.join(sorted(paths)) or '(none)'}"
            )
        return str(paths[key])
    return _PLACEHOLDER.sub(replace, value)


def resolve_argv(argv, paths):
    """Resolve every element of a configured argv."""
    return [resolve_value(str(arg), paths) for arg in argv]


def _number(where, key, value, minimum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where}: '{key}' must be a number, got {value!r}")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{where}: '{key}' must be >= {minimum}, got {value!r}")
    return value


def load_config(path):
    """Read and validate the registry. Returns {"paths": ..., "models": ...}.

    Every failure is a ConfigError naming the file and the offending key: a
    registry that cannot be trusted must not half-load. Values are resolved and
    normalized here, so nothing downstream re-reads YAML or re-guesses a path.
    """
    path = Path(path)
    if not path.exists():
        raise ConfigError(
            f"model registry not found at {path} — models.yaml belongs at the app "
            f"root; set SWITCHBOARD_CONFIG to point at another file"
        )
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from None
    if raw is None:
        raise ConfigError(f"{path} is empty — it must define at least one model")
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: the top level must be a mapping, got {type(raw).__name__}")

    raw_paths = raw.get("paths") or {}
    if not isinstance(raw_paths, dict):
        raise ConfigError(f"{path}: 'paths' must be a mapping, got {type(raw_paths).__name__}")
    paths = {}
    for key, value in raw_paths.items():
        if not isinstance(value, str):
            raise ConfigError(f"{path}: path '{key}' must be a string, got {value!r}")
        paths[str(key)] = str(Path(value).expanduser())

    raw_models = raw.get("models")
    if not isinstance(raw_models, dict) or not raw_models:
        raise ConfigError(f"{path}: 'models' must be a non-empty mapping of id -> spec")

    models, ports = {}, {}
    for model_id, spec in raw_models.items():
        where = f"{path}: model '{model_id}'"
        if not isinstance(spec, dict):
            raise ConfigError(f"{where}: expected a mapping of keys, got {type(spec).__name__}")
        for key in REQUIRED_MODEL_KEYS:
            if key not in spec:
                raise ConfigError(f"{where}: missing required key '{key}'")
        unknown = sorted(set(spec) - set(KNOWN_MODEL_KEYS))
        if unknown:
            # A typo'd key would otherwise be ignored and its intent silently
            # lost (a misspelled stop_grace_s quietly falls back to 5s).
            raise ConfigError(
                f"{where}: unknown key(s) {', '.join(unknown)} — allowed keys: "
                f"{', '.join(KNOWN_MODEL_KEYS)}"
            )
        kind = spec["kind"]
        if kind not in KINDS:
            raise ConfigError(f"{where}: 'kind' must be one of {KINDS}, got {kind!r}")
        if not isinstance(spec["start"], list) or not spec["start"]:
            raise ConfigError(f"{where}: 'start' must be a non-empty argv list, got {spec['start']!r}")
        port = spec["port"]
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            raise ConfigError(f"{where}: 'port' must be an integer 1-65535, got {port!r}")
        if port in ports:
            raise ConfigError(
                f"{where}: port {port} is already used by '{ports[port]}' — models keep "
                f"distinct ports so a harness pointed at the wrong model is refused "
                f"rather than answered by another one"
            )
        ports[port] = model_id

        entry = {
            "name": str(spec["name"]),
            "kind": kind,
            "start": resolve_argv(spec["start"], paths),
            "port": port,
            "health_path": resolve_value(str(spec.get("health_path", DEFAULT_HEALTH_PATH)), paths),
            "load_timeout_s": _number(where, "load_timeout_s", spec["load_timeout_s"], minimum=1),
            "ctx": str(spec.get("ctx", "")),
            "model": str(spec.get("model", model_id)),
        }
        if kind == "systemd":
            stop = spec.get("stop")
            if not isinstance(stop, list) or not stop:
                raise ConfigError(f"{where}: kind 'systemd' needs a 'stop' argv list")
            if "state_dir" in spec:
                raise ConfigError(
                    f"{where}: 'state_dir' only means something for kind "
                    f"'process-group' (a systemd unit has no child environment to set)"
                )
            entry["stop"] = resolve_argv(stop, paths)
        else:
            # run.sh is relative: without a working directory the child cannot
            # find it, so default to the engine checkout the config declares.
            entry["cwd"] = resolve_value(str(spec.get("cwd", "{scream_p100}")), paths)
            if spec.get("state_dir"):
                entry["state_dir"] = str(
                    Path(resolve_value(str(spec["state_dir"]), paths)).expanduser()
                )
            if "stop_grace_s" in spec:
                entry["stop_grace_s"] = _number(where, "stop_grace_s", spec["stop_grace_s"], minimum=0)
        models[model_id] = entry
    return {"paths": paths, "models": models}


CONFIG_PATH = Path(
    os.environ.get("SWITCHBOARD_CONFIG") or Path(__file__).resolve().parent / "models.yaml"
)


def load_registry(path=None):
    """Load the registry, or exit saying why — never a bare traceback."""
    try:
        return load_config(path or CONFIG_PATH)
    except ConfigError as exc:
        raise SystemExit(f"switchboard: {exc}") from None


CONFIG = load_registry()
PATHS = CONFIG["paths"]
MODELS = CONFIG["models"]
STATE_DIR = Path(PATHS.get("state_root", DEFAULT_STATE_ROOT)).expanduser()
STATE_FILE = STATE_DIR / "state.json"
PROCS_FILE = STATE_DIR / "procs.json"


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


def pgid_live_members(pgid):
    """Pids in process group `pgid` that are still runnable.

    Existence via signal 0 is not enough to call a stopped model stopped: a
    child that has exited but whose parent has not reaped it (the launcher, or
    init) is a zombie, stays counted as a group member, and holds nothing. Only
    non-zombie members matter. Returns None when /proc is not readable, so the
    caller falls back to the signal-0 check alone.
    """
    try:
        entries = os.listdir("/proc")
    except OSError:
        return None
    live = []
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as fh:
                rest = fh.read().rsplit(b")", 1)[1].split()
        except (OSError, IndexError):
            continue
        # after the comm field in parens: state, ppid, pgrp
        if len(rest) < 3 or rest[0] == b"Z":
            continue
        try:
            if int(rest[2]) == pgid:
                live.append(int(entry))
        except ValueError:
            continue
    return live


class ProcStore:
    """Persisted launch record: {model_id: pid} for process-group models.

    In memory was enough while the web service was the only caller — it launched
    a model and stopped it from the same process. The CLI is a fresh process per
    command, so the child an earlier `switchboard switch` started is only
    reachable through this file. The pid it records IS the child's pgid
    (start_new_session=True makes it its own group leader).

    Atomic writes (temp + rename), like state.json's, so a concurrent reader can
    never parse half a record; an unreadable one reads as "nothing tracked".
    """

    def __init__(self, path=None):
        self.path = Path(path) if path else PROCS_FILE

    def load(self):
        if not self.path.exists():
            return {}
        try:
            procs = json.loads(self.path.read_text())
        except (ValueError, OSError):
            return {}
        return procs if isinstance(procs, dict) else {}

    def save(self, procs):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(procs, indent=2))
        os.replace(tmp, self.path)

    def record(self, model_id, pid):
        procs = self.load()
        procs[model_id] = int(pid)
        self.save(procs)

    def get(self, model_id):
        """The pid recorded for a model, or None."""
        return self.load().get(model_id)

    def forget(self, model_id, pid=None):
        """Drop a model's record. With `pid`, only if it is still that pid — so a
        stop of an older launch never erases a newer one another process made."""
        procs = self.load()
        if model_id not in procs:
            return
        if pid is not None and procs.get(model_id) != int(pid):
            return
        procs.pop(model_id)
        self.save(procs)


class ModelManager:
    """Stop-current -> wait-for-port-free -> start-target -> poll-health."""

    def __init__(self, store=None, health_check_fn=None,
                 wait_port_free_fn=None, poll_interval=2,
                 wait_vram_idle_fn=None, models=None, state_dir=None,
                 proc_store=None, tick_fn=None):
        # The registry is injected (a test can hand over a temp config's models)
        # and defaults to the one loaded from models.yaml at import.
        self.models = MODELS if models is None else models
        self.state_dir = Path(state_dir) if state_dir else STATE_DIR
        self.store = store or StateStore(self.state_dir / "state.json")
        # Launch records that outlive this process: a `switchboard switch` is a
        # fresh process, and it has to be able to stop what an earlier one
        # started (see ProcStore).
        self.procs = proc_store or ProcStore(self.state_dir / "procs.json")
        self.health_check_fn = health_check_fn or self._http_health
        self.wait_port_free_fn = wait_port_free_fn or self._wait_for_port_free
        self.poll_interval = poll_interval
        self.wait_vram_idle_fn = wait_vram_idle_fn or self._wait_vram_idle
        # Called from every blocking wait (port free, VRAM idle, healthy, group
        # gone) at least every TICK_INTERVAL while the wait runs. The wait is the
        # only place that knows a load is still in progress, so it is what a
        # caller hangs a progress indicator on: `switchboard switch` sets its
        # spinner's tick here and the spinner moves for the whole load. Default
        # is a no-op, so the web app and every older test need know nothing.
        self.tick_fn = tick_fn or (lambda: None)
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

    TICK_INTERVAL = 0.5

    def _poll_pause(self, poll=None):
        """Sleep one poll interval, ticking at least every TICK_INTERVAL.

        The probes stay on `poll_interval` (2s upstream: one health request per
        2s is plenty), but a progress indicator has to move faster than that or
        it looks frozen - measured on the box, the first cut redrew once per 2s
        poll, and the brief asks for ~0.5s. So the pause is sliced, and the tick
        comes before each slice: a manager with poll_interval=0 (tests) still
        gets exactly one tick per poll.
        """
        remaining = max(self.poll_interval if poll is None else poll, 0)
        while True:
            self.tick_fn()
            if remaining <= 0:
                return
            slice_s = min(self.TICK_INTERVAL, remaining)
            time.sleep(slice_s)
            remaining -= slice_s

    def _wait_for_port_free(self, port, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._raw_port_free(port):
                return True
            self._poll_pause()
        return self._raw_port_free(port)

    def _wait_healthy(self, spec, timeout):
        """Poll /health until ready or timeout. Returns True when healthy."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.health_check_fn(spec["port"], spec["health_path"]):
                return True
            self._poll_pause()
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
            self._poll_pause()

    def _wait_pg_gone(self, pgid, timeout):
        """Wait for a whole process group to disappear.

        The counterpart of Popen.wait(timeout=) for a model this process did not
        launch: the pid on record is the group leader, so signal 0 to the group
        tells us whether any member is left. Raises subprocess.TimeoutExpired
        with the same meaning as Popen.wait's.
        """
        deadline = time.time() + max(timeout, 0)
        while True:
            try:
                os.killpg(pgid, 0)   # signal 0: existence check, nothing signalled
            except ProcessLookupError:
                return 0             # the whole group is gone
            except PermissionError:
                return 0             # not ours to signal; nothing to wait for
            live = pgid_live_members(pgid)
            if live is not None and not live:
                return 0             # only reaped-or-zombie members left
            if time.time() >= deadline:
                raise subprocess.TimeoutExpired(pgid, timeout)
            self._poll_pause(poll=min(0.2, self.poll_interval or 0.2))

    def _log_path(self, model_id):
        """Per-model server log: <state dir>/<model>.log (~/.switchboard)."""
        p = self.state_dir / f"{model_id}.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    # -- stop / start --
    def stop(self, model_id):
        """Stop a running model. Returns True if stopped (or not running)."""
        spec = self.models[model_id]
        if spec["kind"] == "systemd":
            result = subprocess.run(spec["stop"], capture_output=True, text=True)
            return result.returncode == 0
        proc = self._procs.pop(model_id, None)
        if proc is not None:
            pid = proc.pid
            wait = lambda grace: proc.wait(timeout=grace)      # noqa: E731
        else:
            # Not launched by THIS process. A previous `switchboard switch` may
            # have recorded the group it started: signal that instead of calling
            # the model already stopped. A pid whose process is gone is
            # "already stopped", not an error.
            #
            # Known window, deliberately not closed: between that process exiting
            # and this read its pid can be reused by an unrelated process, and we
            # would then signal that process's group. Closing it needs pidfd or
            # cgroup tracking — well past what this switchboard needs.
            pid = self.procs.get(model_id)
            if pid is None:
                return True  # not launched by us / already stopped
            wait = lambda grace: self._wait_pg_gone(pid, grace)  # noqa: E731
        # Signal the WHOLE process group (setsid => pgid == pid).
        # The SIGTERM grace is per-model: a process-group engine that has to
        # write its conversation state before exiting (q4e) declares the time
        # it needs, and everything else keeps the original 5s. SIGKILL stays
        # at 5s — it is the last resort, not a second wait.
        for sig, grace in ((signal.SIGTERM, spec.get("stop_grace_s", 5)),
                           (signal.SIGKILL, 5)):
            try:
                os.killpg(os.getpgid(pid), sig)
            except (ProcessLookupError, PermissionError):
                self.procs.forget(model_id, pid)   # nothing left to stop
                return True
            try:
                wait(grace)
                self.procs.forget(model_id, pid)
                return True
            except subprocess.TimeoutExpired:
                continue
        self.procs.forget(model_id, pid)
        return True

    def start(self, model_id):
        """Start a model. For process-group models: setsid + script."""
        spec = self.models[model_id]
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
        # Record it for the next process too: the CLI invocation that stops this
        # model is not this one.
        self.procs.record(model_id, proc.pid)
        return True

    def switch(self, target):
        """Stop current -> wait port free -> start target -> poll health."""
        if target not in self.models:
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
            for mid, spec in self.models.items():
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
            spec = self.models[target]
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
        """{current, health, switching, models: {id: {name, port, ctx, status}}}.

        `current` is only reported when the registry still defines it: after a
        model is renamed or removed (models.yaml is data, so that is a one-line
        edit), a state file naming the old id would otherwise KeyError here -
        and both /api/status and `switchboard list|status` read this.
        """
        state = self.store.load()
        stored_current = state.get("current")
        current = stored_current if stored_current in self.models else None
        with self._lock:
            switching = self._switching
        models = {}
        for mid, spec in self.models.items():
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
        payload = {"current": current, "health": health, "switching": switching, "models": models}
        if stored_current and stored_current != current:
            # Reported, not hidden: the state file still names it, so the
            # operator can see why the box is idle.
            payload["stale_current"] = stored_current
        return payload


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
