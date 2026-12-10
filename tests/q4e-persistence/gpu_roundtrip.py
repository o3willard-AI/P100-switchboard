#!/usr/bin/env python3
"""gpu_roundtrip.py RUN WORK: q4e's saved conversations checked on the cards, one engine start per RUN (each ~5 min to load).
Talks to the engine on stdin/stdout as Strata's server does. Results in WORK/<run>.json; `compare` checks them.

  run1  --restore an empty folder (gate 4: a clean start). Turn 1 (prompt P), SAVEALL, then as if nothing happened: turn 2
        (greedy), turn 2' (sampled, seed), a prompt that shares only P's first 5000 tokens. The uninterrupted baseline.
  run2  --restore the set: turn 2 and turn 2' straight from the restored state (gates 1, 2); then an unrelated prompt and P
        again: P's parked copy (restored into the parked pool) comes back. Ends with SIGTERM (Q4E_STATE_DIR): saves.
  run3  --restore the set with --max-context 32768 (K/V on the cards, not in host memory): P again from the restored device
        checkpoint, the 5000-token prompt from a restored host checkpoint.
  run4  --restore the set with --spec 0 (no draft layer: another state layout): refused, a clean start; P read whole; QUIT
        with Q4E_STATE_DIR on the set: not written over.
"""
import hashlib
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

RUN, W = sys.argv[1], Path(sys.argv[2])
W.mkdir(parents=True, exist_ok=True)
DATA = Path("/data/qwen4-35b-q4e")
PROF = json.loads((DATA / "profile.json").read_text())
SAVED = W / "saved"

sys.path.insert(0, str(DATA / "strata-v0.2.9" / "tools"))
import strata_tokenizer as ST  # noqa: E402

tp = Path(PROF["tokenizer"])
vocab = json.loads((tp / "vocab.json").read_text(encoding="utf-8"))
toks = [None] * len(vocab)
for t, i in vocab.items():
    toks[i] = t
tcfg = json.loads((tp / "tokenizer.json").read_text(encoding="utf-8"))
TOK = ST.Tokenizer(toks, (tp / "merges.txt").read_text(encoding="utf-8").split("\n"), json.loads((tp / "token_type.json").read_text()),
                   tcfg.get("pre") or "qwen35", tcfg.get("special_ids") or None)


def enc(text):
    return TOK.encode(text, parse_special=True)


def chat(user):
    return enc(f"<|im_start|>user\n{user}<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n")


def prompts():
    cache = W / "prompts.json"
    if cache.exists():
        return json.loads(cache.read_text())
    doc = enc((Path.home() / "Scream-P100" / "README.md").read_text(encoding="utf-8"))[:5800]
    head = enc("<|im_start|>user\nRead this document, then answer my questions about it.\n\n")
    tail = enc("\n\nIn three sentences: what is this project for?<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n")
    p = {
        "P": head + doc + tail,
        "T2_TAIL": enc("\n<|im_start|>user\nWhich hardware does it run on, and why that hardware?<|im_end|>\n"
                       "<|im_start|>assistant\n<think>\n\n</think>\n\n"),
        "T3_TAIL": enc("\n<|im_start|>user\nWrite a short poem about it.<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"),
        "IM_END": enc("<|im_end|>"),
        "X": enc("\n\nForget the rest. What is the capital of Slovenia?<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"),
        "Q": chat("Name five rivers in Europe, one line each. " * 20),
    }
    cache.write_text(json.dumps(p))
    return p


class Engine:
    def __init__(self, extra_args=(), drop=(), env_add=None, args_set=None):
        args = list(PROF["args"])
        for k, v in (args_set or {}).items():
            args[args.index(k) + 1] = v
        for k in drop:
            i = args.index(k)
            del args[i:i + 2]
        env = dict(os.environ)
        env.update(PROF["env"])
        env.update({"CUDA_VISIBLE_DEVICES": PROF["gpu"], "Q4E_CKP_EVERY": "2048"})
        env.pop("Q4E_STATE_DIR", None)
        env.update(env_add or {})
        self.log = W / f"{RUN}.engine.log"
        self.cmd = [PROF["exe"], "--serve", *args, *extra_args]
        print("engine:", " ".join(self.cmd), flush=True)
        self.p = subprocess.Popen(self.cmd, cwd=PROF["cwd"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=open(self.log, "w"), text=True, bufsize=1)
        self.q = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        t0 = time.time()
        while True:
            line = self.line(1200)
            assert line is not None, "the engine ended while loading: see " + str(self.log)
            if line.startswith("READY"):
                break
        print(f"loaded in {time.time() - t0:.0f} s", flush=True)

    def _pump(self):
        for line in self.p.stdout:
            self.q.put(line.rstrip("\n"))
        self.q.put(None)

    def line(self, timeout=600):
        return self.q.get(timeout=timeout)

    def send(self, text):
        self.p.stdin.write(text + "\n")
        self.p.stdin.flush()

    def gen(self, ids, max_new=200, keys=""):
        t0 = time.time()
        self.send(f"GEN {max_new}{' ' + keys if keys else ''} {','.join(map(str, ids))}")
        out, resume, done = [], None, None
        while True:
            line = self.line()
            assert line is not None, "the engine ended"
            h = line.split()[0]
            if h == "T":
                out.append(int(line.split()[1]))
            elif h == "RESUME":
                resume = int(line.split()[1])
            elif h == "DONE":
                done = line.split()[1:]
                break
            elif h == "ERR":
                raise AssertionError(line)
        r = {"prompt": len(ids), "resume": resume, "read": len(ids) - resume, "tokens": out, "prompt_ms": float(done[2]),
             "wall_s": round(time.time() - t0, 1), "finish": done[4]}
        print(f"  GEN prompt {len(ids)}: RESUME {resume} -> read {len(ids) - resume} in {done[2]} ms; {len(out)} tokens ({done[4]})", flush=True)
        return r

    def save(self, d):
        self.send(f"SAVEALL {d}")
        line = self.line()
        assert line.startswith("SAVED "), line
        print("  " + line, flush=True)
        return line

    def quit(self):
        self.send("QUIT")
        return self.p.wait(timeout=600)

    def logtext(self):
        return self.log.read_text(errors="replace")


def tree_digest(d):
    h = hashlib.sha256()
    for f in sorted(Path(d).rglob("*")):
        if f.is_file():
            h.update(str(f.relative_to(d)).encode())
            h.update(f.read_bytes() if f.stat().st_size < (1 << 20) else str(f.stat().st_size).encode() + f.read_bytes()[:1 << 20])
    return h.hexdigest()


def du(d):
    return sum(f.stat().st_size for f in Path(d).rglob("*") if f.is_file())


P = prompts()
R = {"run": RUN}


def closed(reply):   # a reply as the next turn's prompt holds it: ended by <|im_end|> (a reply cut at max_new gets one)
    return reply if reply and reply[-1] in (248046, 248044) else reply + P["IM_END"]


def turn2(t1):
    return P["P"] + closed(t1) + P["T2_TAIL"]


def turn3(t1, t2):
    return turn2(t1) + closed(t2) + P["T3_TAIL"]
if RUN == "run1":
    (W / "empty").mkdir(exist_ok=True)
    e = Engine(["--restore", str(W / "empty")])
    R["log_clean_start"] = "no saved conversations" in e.logtext()
    R["t1"] = e.gen(P["P"])
    R["saved_line"] = e.save(SAVED)
    R["saved_bytes"] = du(SAVED)
    R["t2"] = e.gen(P["P"] + R["t1"]["tokens"] + P["T2_TAIL"])
    R["t2s"] = e.gen(P["P"] + R["t1"]["tokens"] + P["T2_TAIL"] + R["t2"]["tokens"] + P["T3_TAIL"], 120, "temperature=1.0 top_p=0.95 seed=7")
    R["x"] = e.gen(P["P"][:5000] + P["X"], 60)
    R["exit"] = e.quit()
elif RUN == "run2":
    base = json.loads((W / "run1.json").read_text())
    e = Engine(["--restore", str(SAVED)])
    R["log_restored"] = [x for x in e.logtext().splitlines() if "restored" in x or "REFUSED" in x or "not restored" in x]
    R["t2"] = e.gen(P["P"] + base["t1"]["tokens"] + P["T2_TAIL"])
    R["t2s"] = e.gen(P["P"] + base["t1"]["tokens"] + P["T2_TAIL"] + R["t2"]["tokens"] + P["T3_TAIL"], 120, "temperature=1.0 top_p=0.95 seed=7")
    R["q"] = e.gen(P["Q"], 40)
    R["t1_again"] = e.gen(P["P"])
    R["log_parked"] = [x for x in e.logtext().splitlines() if "parked conversation" in x and "into slot 0" in x]
    # SIGTERM with Q4E_STATE_DIR: the engine saves and ends (here Q4E_STATE_DIR was not set at start: a second engine below)
    R["exit"] = e.quit()
    sig = W / "sigterm-set"
    e = Engine(env_add={"Q4E_STATE_DIR": str(sig)})
    R["sig_t1"] = e.gen(P["Q"], 20)
    e.p.send_signal(signal.SIGTERM)
    R["sig_exit"] = e.p.wait(timeout=600)
    R["sig_set"] = (sig / "state" / "index").exists()
    R["sig_log"] = [x for x in e.logtext().splitlines() if "SIGTERM" in x or "saved" in x]
elif RUN == "run3":
    e = Engine(["--restore", str(SAVED)], args_set={"--max-context": "32768"})
    R["log_kv"] = [x for x in e.logtext().splitlines() if "K/V for" in x or "restored" in x or "REFUSED" in x]
    R["t1_again"] = e.gen(P["P"])
    R["x"] = e.gen(P["P"][:5000] + P["X"], 60)
    R["exit"] = e.quit()
elif RUN == "run4":
    before = tree_digest(SAVED / "state")
    e = Engine(["--restore", str(SAVED)], args_set={"--spec": "0"}, env_add={"Q4E_STATE_DIR": str(SAVED)})
    R["log_refused"] = [x for x in e.logtext().splitlines() if "REFUSED" in x]
    R["t1"] = e.gen(P["P"])
    R["exit"] = e.quit()
    R["log_not_written_over"] = [x for x in e.logtext().splitlines() if "not saved" in x or "another model" in x]
    R["set_unchanged"] = tree_digest(SAVED / "state") == before
elif RUN == "run5":   # model B (make_model_b.py: one weight changed) against the set the real model saved
    model_b = "/data/q4e-test-model-b/" + Path(PROF["args"][PROF["args"].index("--native") + 1]).name
    before = tree_digest(SAVED / "state")
    e = Engine(["--restore", str(SAVED)], args_set={"--native": model_b}, env_add={"Q4E_STATE_DIR": str(SAVED)})
    R["log_refused"] = [x for x in e.logtext().splitlines() if "REFUSED" in x]
    R["t1"] = e.gen(P["P"])
    R["save_cmd"] = None
    e.send(f"SAVEALL {SAVED}")
    R["save_cmd"] = e.line()
    R["exit"] = e.quit()
    R["log_not_written_over"] = [x for x in e.logtext().splitlines() if "not saved" in x or "not written over" in x]
    R["set_unchanged"] = tree_digest(SAVED / "state") == before
elif RUN == "compare":
    r1, r2, r3, r4, r5 = (json.loads((W / f"run{i}.json").read_text()) for i in (1, 2, 3, 4, 5))
    # the positions of run1's saved slot-0 conversation, as run2's restore read them from its manifest (run4's QUIT, of the same
    # layout, rightly replaced the set with its own afterwards)
    import re
    n_saved = int(re.search(r"slot 0's (\d+) positions", r2["log_restored"][0]).group(1))
    checks = [
        ("gate 4: --restore of an empty folder is a clean start", r1["log_clean_start"] and r1["t1"]["resume"] == 0),
        ("gate 1: turn 2 from the restored state = uninterrupted (greedy, %d tokens)" % len(r1["t2"]["tokens"]), r2["t2"]["tokens"] == r1["t2"]["tokens"]),
        ("gate 1: turn 2' sampled (seed) from the restored state = uninterrupted", r2["t2s"]["tokens"] == r1["t2s"]["tokens"]),
        ("gate 2: after the restore only the delta is read (RESUME %s of %d, saved %d)" % (r2["t2"]["resume"], r2["t2"]["prompt"], n_saved),
         r2["t2"]["resume"] == r1["t2"]["resume"] == n_saved),
        ("restored parked copy of P: RESUME %s of %d, same reply" % (r2["t1_again"]["resume"], r2["t1_again"]["prompt"]),
         r2["t1_again"]["resume"] == r2["t1_again"]["prompt"] - 1 and r2["t1_again"]["tokens"] == r1["t1"]["tokens"] and bool(r2["log_parked"])),
        ("SIGTERM with Q4E_STATE_DIR: saved, exit 0", r2["sig_exit"] == 0 and r2["sig_set"]),
        ("K/V on the cards (--max-context 32768): P from the restored device checkpoint (RESUME %s), same reply" % r3["t1_again"]["resume"],
         r3["t1_again"]["resume"] == r3["t1_again"]["prompt"] - 1 and r3["t1_again"]["tokens"] == r1["t1"]["tokens"]),
        ("restored host checkpoint: the 5000-token prompt RESUME %s (uninterrupted %s), same reply" % (r3["x"]["resume"], r1["x"]["resume"]),
         r3["x"]["resume"] == r1["x"]["resume"] and 0 < r1["x"]["resume"] <= 5000 and r3["x"]["tokens"] == r1["x"]["tokens"]),
        ("--spec 0 (the draft layer's K/V is there all the same): the same layout, accepted; P from it (RESUME %s), same reply"
         % r4["t1"]["resume"], not r4["log_refused"] and r4["t1"]["resume"] == r4["t1"]["prompt"] - 1 and r4["t1"]["tokens"] == r1["t1"]["tokens"]),
        ("gate 3: model B (one weight changed) refuses the real model's set, a clean start (RESUME %s)" % r5["t1"]["resume"],
         bool(r5["log_refused"]) and r5["t1"]["resume"] == 0),
        ("gate 3: model B's SAVEALL and QUIT did not write over it (%s)" % r5["save_cmd"],
         r5["set_unchanged"] and bool(r5["log_not_written_over"]) and r5["save_cmd"].startswith("ERR SAVEALL")),
        ("every engine exited 0", r1["exit"] == r2["exit"] == r3["exit"] == r4["exit"] == r5["exit"] == 0),
    ]
    for name, ok in checks:
        print(("ok    " if ok else "FAIL  ") + name)
    print(f"saved set: {r1['saved_bytes'] / 1e6:.1f} MB; {r1['saved_line']}")
    print(f"turn 2 prompt read: uninterrupted {r1['t2']['read']} tokens in {r1['t2']['prompt_ms']} ms; restored {r2['t2']['read']} in {r2['t2']['prompt_ms']} ms; "
          f"no restore (run4, P) {r4['t1']['read']} tokens in {r4['t1']['prompt_ms']} ms")
    sys.exit(0 if all(ok for _, ok in checks) else 1)
    # noqa
if RUN != "compare":
    (W / f"{RUN}.json").write_text(json.dumps(R))
    print(json.dumps({k: v for k, v in R.items() if not isinstance(v, dict)}, indent=1))
