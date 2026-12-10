#!/usr/bin/env python3
"""pics_e2e.py WORK: a conversation with a picture, through Strata's server (run.sh) and the picture encoder, saved and restored.

  A  one server: turn 1 (a picture and a question), turn 2 (a follow-up). The uninterrupted run.
  B  a server with Q4E_STATE_DIR: turn 1, then the server stopped (SIGTERM to Strata, which sends QUIT: the engine saves).
  C  a server with the same Q4E_STATE_DIR: the engine restores; turn 2.
C's turn 2 must be A's (greedy), and its prompt read only the follow-up (cached_tokens; the engine's RESUME)."""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

W = Path(sys.argv[1])
W.mkdir(parents=True, exist_ok=True)
DATA = os.environ.get("Q4E_TEST_DATA", "/data/q4e-vision-test")
REPO = Path.home() / "q4e-work"
PIC = str(REPO / "docs" / "hy4-scream-p100.jpg")
PORT = 8090
STATE = W / "state"
LOG = Path(DATA) / "logs" / "q4e.log"


def http(path, body=None, timeout=900):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def start(name, state):
    env = dict(os.environ)
    env.pop("Q4E_STATE_DIR", None)
    if state:
        env["Q4E_STATE_DIR"] = str(state)
    out = open(W / f"server-{name}.log", "w")
    p = subprocess.Popen(["bash", str(REPO / "run.sh"), DATA, "--port", str(PORT), "--host", "127.0.0.1"], env=env, stdout=out,
                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    log_from = LOG.stat().st_size if LOG.exists() else 0
    t0 = time.time()
    while True:
        assert p.poll() is None, f"server {name} ended: see {W}/server-{name}.log"
        try:
            if http("/health", timeout=5).get("loaded"):
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(5)
    print(f"server {name} up in {time.time() - t0:.0f} s", flush=True)
    return p, log_from


def stop(p):
    p.send_signal(signal.SIGTERM)   # run.sh execs Strata's server: SIGTERM to it alone; it sends QUIT to the engine
    p.wait(timeout=120)
    for _ in range(60):
        if subprocess.run(["pgrep", "-f", f"engine-q4e/build/q4e --serve"], capture_output=True).returncode != 0:
            return p.returncode
        time.sleep(1)
    raise AssertionError("the engine is still running")


def engine_log(since):
    with open(LOG, errors="replace") as f:
        f.seek(since)
        return f.read()


def ask(messages):
    r = http("/v1/chat/completions", {"model": "q4e", "messages": messages, "max_tokens": 120, "temperature": 0,
                                       "reasoning_effort": "none"})
    return r["choices"][0]["message"]["content"], r["usage"]


T1 = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": PIC}},
                                   {"type": "text", "text": "Describe this picture in two sentences."}]}]


def t2(reply):
    return T1 + [{"role": "assistant", "content": reply}, {"role": "user", "content": "Which colours stand out most? One sentence."}]


R = {}
# A: uninterrupted
p, since = start("A", None)
a1, u1 = ask(T1)
a2, u2 = ask(t2(a1))
R["A"] = {"t1": a1, "t1_usage": u1, "t2": a2, "t2_usage": u2, "exit": stop(p)}
print("A", json.dumps(R["A"])[:600], flush=True)
# B: turn 1, saved on the way out
p, since = start("B", STATE)
b1, ub1 = ask(T1)
R["B"] = {"t1": b1, "t1_usage": ub1, "exit": stop(p)}
lb = engine_log(since)
R["B"]["log_saved"] = [x for x in lb.splitlines() if "saved in" in x or "saving" in x or "ERROR" in x]
R["B"]["manifests"] = {str(m.relative_to(STATE)): m.read_text() for m in sorted(STATE.glob("state/conv-*/manifest"))}
print("B", json.dumps(R["B"])[:1500], flush=True)
# C: restored, turn 2
p, since = start("C", STATE)
lc = engine_log(since)
R["C"] = {"log_restored": [x for x in lc.splitlines() if "restored" in x or "REFUSED" in x or "saved conversation" in x]}
c2, uc2 = ask(t2(b1))
R["C"].update({"t2": c2, "t2_usage": uc2, "exit": stop(p)})
lc = engine_log(since)
R["C"]["log"] = [x for x in lc.splitlines() if "RESUME" in x or "slot 0" in x or "restored" in x][:20]
print("C", json.dumps(R["C"])[:1500], flush=True)
(W / "pics.json").write_text(json.dumps(R, indent=1))

images = [m for m in R["B"]["manifests"].values() if any(x.startswith("images=") and len(x) > 7 for x in m.splitlines())]
cached = lambda u: (u.get("prompt_tokens_details") or {}).get("cached_tokens")  # noqa: E731
checks = [
    ("turn 1 the same in A and B", R["A"]["t1"] == R["B"]["t1"]),
    ("B saved a conversation with its picture's place (images=...)", bool(images)),
    ("C restored it", any("restored from" in x for x in R["C"]["log_restored"]) and not any("REFUSED" in x for x in R["C"]["log_restored"])),
    ("turn 2 after the restore = uninterrupted (%d chars)" % len(R["A"]["t2"]), R["C"]["t2"] == R["A"]["t2"]),
    ("turn 2's prompt: cached %s of %s after the restore, %s of %s uninterrupted" % (cached(uc2), uc2["prompt_tokens"], cached(u2), u2["prompt_tokens"]),
     cached(uc2) == cached(u2) and cached(uc2) and cached(uc2) > uc2["prompt_tokens"] // 2),
    ("every server ended 0", R["A"]["exit"] == R["B"]["exit"] == R["C"]["exit"] == 0),
]
for name, ok in checks:
    print(("ok    " if ok else "FAIL  ") + name)
print("picture manifest line:", [x for m in images for x in m.splitlines() if x.startswith("images=")])
sys.exit(0 if all(ok for _, ok in checks) else 1)
