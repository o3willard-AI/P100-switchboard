# wi-psb-08: persist process-group tracking so the CLI can stop what it didn't start

Assignee: Mark. Repo: `o3willard-AI/P100-switchboard` (main). Follow-up found by
the fresh-install proof's self-test.

## Preamble

The self-test now switches qwen27b and q4e cleanly (both healthy) and the q4e
chat answers, but the *switch away* from q4e fails with `could not free port 8080
(q4e still listening)` and the hint "a process-group model can only be stopped
by the process that started it."

Root cause: `ModelManager` tracks process-group models in `self._procs`
(in-memory only). That was fine for the long-running web service, but the CLI is
now the primary interface and every `switchboard switch` is a **fresh process** —
so invocation N has no record of the process group invocation N-1 launched,
`stop(q4e)` returns "not launched by us" without killing anything, and the
port-free wait fails. The tracking has to persist.

## Pull to head FIRST

```
git fetch origin && git checkout main && git pull --ff-only origin main
git checkout -b wi-psb-08
```

Never work on an existing or stale branch.

## The task

1. **Persist the launched process group.** In `ModelManager.start()`, for a
   `process-group` model, after the `setsid` `Popen`, record the child's PID
   (which equals its PGID, since `start_new_session=True`) in the state store
   (e.g. `~/.switchboard/procs.json`, keyed by model id, alongside `state.json`).
   Write it atomically (temp file + rename) so a half-written record can't be
   read.

2. **Read it back on stop.** In `ModelManager.stop()`, for a `process-group`
   model, when `self._procs.pop(model_id, None)` is `None` (this process did not
   launch it), read the persisted PID and signal *that* process group instead of
   returning `True` early — same SIGTERM/SIGKILL + `stop_grace_s` sequence, using
   `os.killpg`. Preserve the existing behaviour exactly for a model *this*
   process launched.

3. **Clean up and tolerate staleness.** On a successful stop (or when
   `ProcessLookupError`/`PermissionError` shows the group is already gone),
   remove the persisted record. A persisted PID whose process no longer exists
   is "already stopped", not an error. Note the small PID-reuse window in a
   comment; do not attempt to solve it (out of scope).

4. **Systemd models are unaffected** — they are stopped by `systemctl`, not by
   tracking.

5. **Tests.** Add coverage for: start records the PID; a *second* manager
   instance (fresh `_procs`) stops the process group via the persisted PID; a
   stale record is cleaned up; a systemd model is untouched. Keep the existing
   seams (injectable `models`, `state_dir`, `health_check_fn`, etc.).

6. **No new dependency.**

## DONE gate

- A fresh `switchboard switch q4e` followed by a *separate* `switchboard switch
  <other>` stops q4e's process group (the second invocation stops what the first
  started) — proven by the self-test's switch-away no longer failing.
- `python3 -m pytest tests/ -q` is green, including the new persistence tests.
- Paste the PR URL as your final message.
