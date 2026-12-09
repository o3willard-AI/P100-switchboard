# Task — q4e KV-cache persistence (save/restore to disk)

> **For:** a Claude (Anthropic) model running Claude Code, locally on the
> desktop, with SSH access to the inference box. You have **no prior context**
> on this codebase — everything you need is here or reachable by reading the
> source named below.
>
> **Scope discipline:** implement exactly the engine-side persistence described
> here. Do NOT touch the `model-switcher` orchestration (that is a separate
> slice done elsewhere), do NOT change inference math, and do NOT add any
> deployment-specific value (IPs, model paths, credentials) to the code — this
> will later be carved out and donated upstream, so keep it generic.

## Goal

When the inference box switches between models, the outgoing model's KV cache
is destroyed and the whole context must be re-prefilled when it returns — slow
to first token and wasteful. Make the `q4e` engine **save its per-conversation
state to disk on shutdown** and **restore it on startup**, so after a restore
only the *delta* (new tokens since the save) is prefilled.

## Where the code lives

- Box: `infer-p100` (`192.168.101.16`), user `sblanken`, `sshpass -p <lab password>`.
- Engine: `~/Scream-P100/engine-q4e/src/`
  - `q4e.cu` (~3800 lines) — the engine: model, KV cache, kernels.
  - `q4e_serve.cpp` / `q4e_serve.hpp` — the OpenAI-compatible server, slots,
    the stdin command loop.
  - `q4e_kern.cuh`, `q4e_fast.cuh`, `q4e_pf.cuh`, `q4e_pf_read.cuh`,
    `q4e_win.cuh` — kernels.
  - `q4e_mock.cpp` — a CPU mock of the engine (useful for fast logic tests
    without the GPU).
  - `gguf_min.cpp` / `gguf_min.hpp` — minimal GGUF weight loader.
- Build: `CUDA=/usr/local/cuda-12.4 bash engine-q4e/build.sh` (nvcc 12.4,
  host g++-13). The binary is `engine-q4e/build/q4e`.
- Run (via `~/Scream-P100/run.sh`): `bash run.sh /data/qwen4-35b-q4e --port 8080 --host 0.0.0.0`.
  Health: `GET /health` → `{"loaded": true, ...}`. OpenAI API at `:8080/v1`.

## What already exists (read these before writing anything)

The engine is already most of the way there — your job is **persistence to
disk**, not re-inventing the machinery:

1. **Tiered KV cache in host memory.** `Engine::alloc_kv()` (`q4e.cu` ~line 880)
   allocates, per attention layer: `L->Kc` / `L->Vc` (host-memory K/V for the
   GPU-cached positions), `L->Kraw` / `L->Kpool` (compressed key index), and —
   when the full context does not fit in VRAM (`kv_tier`) — a `KvTier` with
   `Kh` / `Vh` = **mapped host memory for every position** plus a GPU block
   cache (`bt`, `own`, `ref`, `hand`). The full K/V for a long conversation
   therefore already lives in host RAM.

2. **Recurrent-state checkpoints.** `Engine::each_state(Card&, F)` enumerates
   the per-layer recurrent states (`conv_st`, `S`, `ple_hist`).
   `save_ckpt()` / `load_ckpt()` snapshot them to/from a device buffer
   (`kc.ck`, positioned at `ck_pos`); `save_hckpt()` snapshots them to
   page-locked host memory (`HostCkpt`, every `Q4E_CKP_EVERY`=65536 positions,
   ~33 MB/card), and `load_best_ckpt(p)` resumes from the newest checkpoint at
   or before position `p` — this is the existing "resume and prefill only the
   delta" path. All in `q4e.cu` ~lines 1040–1120.

3. **Token history.** `Engine::hist` (a `std::vector<int>` of token ids) is the
   prompt record; its size is the position. `hist.resize(n)` re-seats it on a
   checkpoint load.

4. **Conversation state in the server.** `q4e_serve.cpp` holds per-slot
   `ctx` (`std::vector<int>` conversation) and the request loop; the engine
   reads stdin commands (`STOP`, `BSTOP <slot>`, `BYIELD <slot>`) — see the
   loop at ~line 198.

5. **Env knobs (already plumbed):** `Q4E_KV_CACHE`, `Q4E_KV_MIN_CACHE`,
   `Q4E_KV_KEEP_MIB`, `Q4E_KV_KEEP_TIER_MIB`, `Q4E_CKP_EVERY`, `Q4E_BATCH_DRAFTS`,
   `Q4E_KV_COPY`.

## The task

Add a **generic** save/restore-to-disk path. Two halves:

### A. Save (on shutdown)

Add a way to dump each conversation's state to files before the process exits.
The cleanest hook is a new stdin command (alongside `STOP`/`BSTOP`/`BYIELD`),
e.g. `SAVE <slot> <dir>` and `SAVEALL <dir>`, plus a SIGTERM handler that runs
`SAVEALL` to a configured default directory (env `Q4E_STATE_DIR`, default
`/data/q4e-cache` — but keep the default a plain relative name, not our path).

For each slot/conversation, write three files:

- `ctx.bin` — the token history (`hist` / the slot's `ctx`): the id sequence.
- `states.bin` — the recurrent states, via the **existing** `each_state`
  enumeration: copy each state (device → host) and write the bytes. Use the
  same layout `save_hckpt()` already produces.
- `kv.bin` — the K/V: the host-memory K/V that represents the conversation's
  positions (`Kc`/`Vc` and, when `kv_tier`, the used region of `Kh`/`Vh`) plus
  the index (`Kraw`/`Kpool`) and the tier block-cache metadata needed to
  reconstruct which positions are valid. Write only the positions actually
  used (up to `hist.size()`), not `MAXPOS`.

Also write a tiny `manifest` (positions, slot id, model fingerprint — model
name/hash from the loaded profile, so a restore from a different model is
refused loudly rather than silently corrupting).

### B. Restore (on startup)

Add `--restore <dir>` (and honour `Q4E_STATE_DIR`). On startup after the model
is loaded but before serving: for each saved conversation, read the manifest +
three files, re-seat the recurrent states (host → device, same layout as
`load_best_ckpt`), re-seat `hist`/`ctx`, and re-populate the K/V host buffers
+ tier metadata so the positions are valid. The next request for that
conversation must prefill **only the delta** (new tokens past the restored
position) — which is exactly what `load_best_ckpt` + the position-based K/V
already enable.

## Design rules

- **Generic.** No IPs, no `/data/qwen4-35b-q4e`, no credentials in the code.
  Directory defaults via env, model fingerprint from the loaded profile.
- **Refuse loudly.** If the manifest's model fingerprint does not match the
  loaded model, or the files are truncated/corrupt, log an error and start
  clean — never half-restore into a corrupted state.
- **Fail-closed on the math.** Do not change any kernel, state size, or the
  checkpoint semantics of `each_state`/`load_best_ckpt` — reuse them. The save
  is byte-for-byte what those already enumerate, just written to disk.
- **Reuse, don't re-implement.** `each_state` for the states; `hist`/`ctx` for
  the tokens; the existing tier bookkeeping for the K/V.

## Done gate (all of these, verified)

1. `SAVEALL <dir>` + `--restore <dir>` round-trip: a conversation saved, the
   engine restarted with `--restore`, and the next completion produces the
   **same continuation** as an uninterrupted run (same logits/token) — i.e. the
   restore is correctness-preserving, not just "doesn't crash".
2. The restore prefills only the delta: after a save at position N, restoring
   and continuing with M new tokens runs the prefill for ~M tokens, not N+M
   (prove it with a log line or a counter, not by timing alone).
3. A save from model A and a restore attempt on model B is refused (fingerprint
   mismatch), with a clear error.
4. Empty/absent state dir → clean start, no error.
5. `engine-q4e/build.sh` compiles clean (the existing `-Wterminate` warnings in
   `q4e_pf_read.cuh` are pre-existing and acceptable), and the engine still
   serves `/health` + `/v1` normally.
6. The `q4e_mock.cpp` CPU path, if it exercises the new save/restore, is
   updated; otherwise note in your summary why it is out of scope.

## How to work

- SSH to `infer-p100` and edit `~/Scream-P100/engine-q4e/src/` in place (it is
  a git repo on `main`; do not push, do not create branches — you are editing
  the local working copy only).
- Build with `CUDA=/usr/local/cuda-12.4 bash engine-q4e/build.sh`; run with
  `bash run.sh /data/qwen4-35b-q4e --port 8080 --host 0.0.0.0`; smoke-test via
  `curl -s localhost:8080/health` and a `/v1/chat/completions` call.
- Write your summary + the exact file changes + the verification evidence
  (the round-trip token match, the delta-prefill counter, the fingerprint
  refusal) as your final message. Do not claim a verification you did not run.
