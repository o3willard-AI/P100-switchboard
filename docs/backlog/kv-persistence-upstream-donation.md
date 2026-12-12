# Backlog — carve out generic KV persistence for upstream donation

**Status:** deferred — see `docs/backlog/upstream-donations.md` (the consolidated
list). The local implementation is proven end-to-end; the hold is now the
pressure-testing gate.

**Goal.** Once our KV-cache save/restore (for model switching) is working and
bulletproof on `infer-p100`, carve out the *generic* engine-side persistence
(the `q4e` K/V + recurrent-state save/restore) and propose it upstream to
`Megla123/Scream-P100` as a standalone feature — no deployment specifics.

**What we build now (kept for ourselves):** the full save/restore path wired
into `q4e` + the `model-switcher` orchestration (save-on-switch-out,
restore-on-switch-in), tuned to our setup.

**What gets donated later:** only the generic engine feature —
- serialize the K/V (mapped host memory) + recurrent states (`each_state`) +
  conversation token history (`hist`) to disk;
- deserialize on restart (`--restore <dir>`) and prefill only the delta.

**Conditions before donation:**
- strip everything deployment-specific (our IPs, `/data/qwen4-35b-q4e` paths,
  creds — the save path is a `fwrite` over already-enumerated buffers, so it is
  naturally portable);
- frame it as "persist/resume conversation state", not "save before we switch
  models";
- validated locally first (bulletproof), then offered as a PR.

**Related:** `docs/planning/claude-q4e-kv-persistence.md` (the engine work).
