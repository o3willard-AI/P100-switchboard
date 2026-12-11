# wi-psb-07: fix `build.sh --32g` (split-engine SSD patch is stale against the engine)

Assignee: Mark. Repo: `o3willard-AI/P100-switchboard` (main). Follow-up to task 4
(`install.sh`). Found by the fresh-install proof.

## Preamble

The fresh-install proof ran `bash install.sh --self-test` on a sanitized
`infer-p100` and it died in section 3 (`models`) at the low-RAM split-engine
build:

```
ssd_patch.py: engine.cu: 0 matches, want 1:
    for (int k = 0; k < n; ++k) {
        const int i = out[(size_t) k], s = to + k;
build.sh: engine-32g/'s patches did not apply to engine/
```

The upstream `Megla123/Scream-P100` `build.sh --32g` copies `engine/` into
`build-32g/engine-32g` and applies `engine-32g/`'s four patch scripts
(`ssd_patch.py`, `ssd3_patch.py`, `ssd3f_patch.py`, `ssd3g_patch.py`), each a
list of find-and-replace `rep(name, old, new, count=1)` edits. One of
`ssd_patch.py`'s `rep("engine.cu", …)` calls looks for the loop
`for (int k = 0; k < n; ++k) { const int i = out[(size_t) k], s = to + k;`
and it is no longer in `engine/engine.cu` at the pinned commit `bdb2f60` — the
engine's refill loop was refactored upstream without updating the patch. This is
why the pre-provisioned box masked it: its `build-32g/` was a stale build from
before the refactor.

## Pull to head FIRST

```
git fetch origin && git checkout main && git pull --ff-only origin main
git checkout -b wi-psb-07
```

Never work on an existing or stale branch.

## The task

1. **Find every stale pattern, not just the first.** Read `engine-32g/ssd_patch.py`
   (and `ssd3_patch.py`/`ssd3f_patch.py`/`ssd3g_patch.py`) against
   `engine/engine.cu` at `bdb2f60`. The first `rep()` that fails stops the run, so
   the later ones are unverified. Identify which `rep()` calls no longer match
   the refactored engine and what the refactored code looks like now.

2. **Correct the patterns.** Ship the fix as a patch against Scream-P100
   `@ bdb2f60` — `patches/engine-32g-ssd.patch` — that updates the stale
   `rep()` old-patterns to match the current `engine.cu` (and `model.cpp` /
   `p100_dma.cuh` / `prefill.cu` if any of those drifted too). Preserve the
   *new* text exactly — only the `old` pattern may change, so the SSD-expert
   offload logic it injects is unchanged. This is "patch, don't fork", the same
   pattern we use for `q4e-kv-persistence.patch` and `strata-engine-stderr.patch`.

3. **Apply script + wiring.** Add `scripts/patch-engine-32g-ssd.sh` (idempotent,
   mirroring `scripts/patch-q4e-kv-persistence.sh` and `scripts/patch-strata-stderr.sh`:
   reverse-check → skip, check → apply, else a clear "port to this checkout"
   error) and wire it into `install.sh` in the `models` section, so the patch is
   applied to the Scream-P100 checkout **before** `build.sh --32g` runs.

4. **No new dependency.**

## DONE gate

- `patches/engine-32g-ssd.patch` + `scripts/patch-engine-32g-ssd.sh` exist; the
  script is idempotent and fails clearly on a diverged checkout.
- `install.sh` applies it before `build.sh --32g`.
- `cd ~/Scream-P100 && bash build.sh --32g` succeeds and produces
  `build-32g/split/strata-split-2` on `infer-p100` (run this to prove it).
- `python3 -m pytest tests/ -q` is green.
- Paste the PR URL as your final message.
