# wi-psb-03: Weights manifest follow-up

Assignee: Mike. Repo: `o3willard-AI/P100-switchboard` (main). Follow-up to
wi-psb-02 (install manifest + profile generator) — fixes the weights section.

## Context

Your wi-psb-02 merged, but the `weights` section of `install-manifest.yaml` has
gaps I found by hashing the actual files on `infer-p100`. Fix them in one pass.

## Pull to head FIRST

```
git fetch origin && git checkout main && git pull --ff-only origin main
git checkout -b wi-psb-03
```

## The fixes

1. **Two Flash-Next files are missing** from the weights entry:

   - `mmproj-Qwen3.8-Flash-Next-BF16.gguf` (vision projector) at
     `/data/flash-next/models/`, 907 MB, sha256
     `b1a82259702816a5330d7bd7607cd9676b11780e79ff7348c21103ff3ce49bd0`.
   - `mtp-q2_0.gguf` (MTP draft model) at `/data/flash-next/prep/`, 889 MB,
     sha256 `a22206a4d74eafbf31063a84610292535fb3b49af9a339963817fd04aed81e4d`.

   Add both with their source URL if determinable (the mmproj is the Flash-Next
   vision projector; the mtp draft may be *generated* at install rather than
   downloaded — record where it comes from either way), else a clear TODO.

2. **Two files' SHA-256 do not match the box**, because the box runs
   locally-modified weights:

   - `qwen27b` (`Qwen3.8-27B-UD-Q5_K_M.gguf`): box sha256
     `2de73110cb254cbf09b54b717578dadff12ef1194e7271527e68202f39ba4bfd`
     (your manifest has the HF oid `e2771d4c…`).
   - `q4e` shard 1 (`Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf`): box sha256
     `c70ce391c1a6bb464837e52c5c5648292cb48b7ab38fb01b2238ed0676b97cb8`
     (your manifest has `df7f699d…`). This one is confirmed to have the
     `graft_mtp.py` MTP patch applied in place (see the engine's
     `engine-q4e/src/gguf_min.cpp`).

   For each, annotate the manifest with the modification step (what script, what
   it changes) and the box's resulting hash, so a fresh install can reproduce
   the box's working weights instead of downloading pristine HF and silently
   diverging.

3. **While you're in there, catch anything else:** cross-check every file the
   q4e engine's `profile.json` references — its `args` point at the GGUF,
   `--draft-vocab` (under `engine/data/`), the `tokenizer` (under `prep/`), and
   the MTP blob — and every file the other two models need, against the
   manifest. Any auxiliary file the box needs to actually run a model belongs in
   the manifest (or must be explicitly marked "generated at install").

## DONE gate

- The `weights` section lists every weight + auxiliary file the three models
  need, each with the box's actual SHA-256 and a source URL or a provenance note
  naming the modification step.
- Nothing the engine's `profile.json` `args` / `tokenizer` / `draft-vocab`
  fields reference is missing from the manifest.
- Paste the PR URL as your final message.
