# Deployment follow-ups (from the q4e persistence rollout)

Two integration gaps found while deploying the q4e KV persistence end-to-end on
`infer-p100`. Both are documented, reproducible, and scoped here for whoever picks
them up.

## FU-1 — Strata's engine spawn drops the parent environment (env whitelist)

**Where:** upstream `Niko1221/Strata` (the `serve/` engine-spawn path) + our
`P100-switchboard` generator workaround.

**Symptom (confirmed live):** the switcher sets `Q4E_STATE_DIR` in the process
environment, and it reaches `serve/server.py` (verified in `/proc/<pid>/environ`),
but the engine binary's `/proc/<pid>/environ` does **not** carry it. Result: the
engine never auto-saves/restores — the state dir stays untouched across a clean
stop.

**Root cause:** Strata launches the engine with an environment built only from
`profile.json["env"]` (a whitelist — `Q4E_SLOT_CTX`, `Q4E_KV_*`, etc.), dropping
the parent process's environment entirely.

**Impact:** any environment-driven engine knob fails to propagate through the
process env. Affected today: `Q4E_STATE_DIR` (persistence) and
`Q4E_STATE_KEY_FILE` (HMAC signing) — both are read from the env and both were
silently inert until the profile.json hand-edit.

**Fix (upstream, preferred):** inherit-and-override — the engine's env should be
`os.environ | profile.json["env"]` (or equivalent), not the whitelist alone. This
is a one-line change at the spawn site and removes the whole class of bug.

**Interim (ours, already done by hand):** write `Q4E_STATE_DIR` into
`profile.json["env"]`. Fold this into the `gen-profile.py` generator (§5 of the
generalization plan) so a `setup.sh` regen can never drop it again.

**Verification:** after either fix, `pgrep -f engine-q4e/build/q4e` →
`/proc/<pid>/environ` shows `Q4E_STATE_DIR`, and a stop lands a `q4e-state-2` save
(the exact round-trip run on `infer-p100`).

## FU-2 — FIXED (wi-psb-06): the engine's save/restore stderr is not captured in the switcher log

**Where:** `P100-switchboard` (log capture) or upstream Strata (stderr routing).

**Symptom:** the q4e engine's persistence status lines — `restored from …`,
`ERROR … REFUSED`, `… conversation(s) saved` — never appear in
`~/.model-switcher/q4e.log`. The log shows Strata's `[strata] …` lines and the
`ready:` banner, but nothing from the engine process.

**Root cause:** the engine is launched by `serve/server.py` (via `lifeline.popen`)
as a grandchild of `run.sh`; its stderr is not routed into the stream the
switcher tee's to the log.

**Impact:** operators cannot tell from the normal log whether a restore happened,
whether a save was cut off, or whether an old-format set was refused — the exact
signals that matter when a switch misbehaves. Today they must ssh in and inspect
the state dir by hand.

**Fix (shipped):** `patches/strata-engine-stderr.patch` +
`scripts/patch-strata-stderr.sh`, applied by `install.sh`'s `models` section. The
exact drop is `StrataEngine.__init__` (`serve/server.py`), which opens the config's
`log` file and passes it as the engine's `stderr` — the file the start narrator
reads, not the stdout the switcher tee's. The patch adds `serve/engine_status.py`,
which follows that file and re-states the persistence lines on the server's stdout
behind the `[strata] ` marker, exactly as `narrate_start` and `echo_requests`
already do. The engine's stdin/stdout token protocol is untouched (nothing reads a
pipe differently), and no dependency is added.

**Evidence (infer-p100, 11 Dec):** the switcher's `q4e.log` held 0 persistence
lines before (709 KB) against 3 save/restore lines in the engine's own
`/data/qwen4-35b-q4e/logs/q4e.log`. With `StrataEngine` started from the patched
checkout and stdout redirected the way `ModelManager.start()` does, the log gains
`[strata] q4e serve: SIGTERM: saving the conversations …` and
`[strata] q4e serve: 7 conversation(s) saved … in 31 ms`; the same driver on the
unpatched checkout gains none (2 vs 0). `serve/test_engine_status.py` (shipped in
the patch, runs without a GPU) covers the filter and the follower.

**Not covered, deliberately:** the split engine's `conversation cache: …` lines
(flash-next, a different mechanism — 13 in its own log, 0 in the switcher's). Add
`conversation cache` to `STATUS_LINE` if those are wanted too.

**Residual:** the running deploy on `infer-p100` keeps its existing Strata
checkout; the lines appear after that checkout is patched and the model is
restarted (the patch script says so).

**Verification:** a switch-to-then-away-from `q4e` leaves `restored from …` on the
first start and `… saved` on the stop, both visible in the log.
