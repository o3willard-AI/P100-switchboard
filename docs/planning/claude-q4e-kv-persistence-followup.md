# Task — q4e KV-cache persistence: follow-up (crypto hash + upstream rebase)

> **For:** Claude Code, running locally on the desktop with SSH access to the
> inference box. This is a **follow-up** to your prior `q4e` conversation
> persistence work (engine PR in `model-switcher`, patch
> `patches/q4e-kv-persistence.patch`). You built `SAVEALL`/`SAVE`,
> `--restore`/`Q4E_STATE_DIR`, fingerprinting, atomic saves and the mock. That
> work is merged and deployed — this brief is the two follow-ups flagged in its
> review. Everything you need is here or in the source named below.

## Goal

Two defects to fix in the `q4e` engine's save/restore path:

1. **Replace the non-cryptographic integrity hash with a cryptographic one.**
   The engine hashes file contents and the model fingerprint with `Hash64`, a
   64-bit mixing hash. It catches accidental corruption, but it is not a
   tamper boundary — anyone who can write the state directory and recompute the
   manifest could forge a "valid" set. Swap it for SHA-256.
2. **Rebase the patch onto upstream and cover the new picture-input state.**
   The patch is written against `Megla123/Scream-P100` at commit `20e8f0b`.
   Upstream `main` has since moved ~22 commits ahead, adding **picture input**
   — each slot carries new state that the current save/restore does not
   persist. Rebase the persistence work onto current upstream and extend it to
   save/restore that state.

## Where the code lives

- Box: `infer-p100` (`192.168.101.16`), user `sblanken`, `sshpass -p <lab password>`.
- Engine: `~/Scream-P100/engine-q4e/src/`
  - `q4e.cu` — the engine: `state_fingerprint()`, `save_conv()` /
    `save_convs()`, `restore_conv()`, `conv_parts()`, `parked_parts()`,
    `each_slot_buf()`, `each_state()`, `empty_tier_caches()`.
  - `q4e_serve.cpp` / `q4e_serve.hpp` — the `Hash64` class, `StateFile`
    (`create`/`open`/`put`/`get`/`finish`/`size_of`/`hash`), `Manifest`,
    `read_manifest`/`write_manifest`, `SAVE`/`SAVEALL`/`QUIT`, `term_signal_setup()`.
  - `q4e_mock.cpp` — the CPU mock's `save_state`/`restore_state` (uses
    `Hash64` too — update it in lockstep).
  - `serve/test_protocol.py` — the protocol suite (18 tests incl. the 7
    save/restore ones; run with `python3 serve/test_protocol.py`).
- Build: `CUDA=/usr/local/cuda-12.4 bash engine-q4e/build.sh`.
- Run: `bash run.sh /data/qwen4-35b-q4e --port 8080 --host 0.0.0.0`.
- The current engine commit on the box: `b475a16` (local `main`, not pushed).

## Part 1 — cryptographic hash (do this on the current base first)

`Hash64` (in `q4e_serve.cpp`, declared in `q4e_serve.hpp`) is the single hash
primitive used everywhere: `StateFile::hash()` for file integrity, and
`state_fingerprint()` for the model + layout fingerprint. Its result is stored
in the manifest as a 16-hex-char string (`hex64(...)`).

Replace `Hash64` with a **self-contained SHA-256** — no new external
dependency (the engine is stdlib-only plus CUDA; OpenSSL would violate the
"bind it ourselves" rule). A compact public-domain SHA-256 implementation
(~100 lines) is the expected shape. Concretely:

- New hash output is 32 bytes / 64 hex chars. Every manifest line that stores
  a hash (`"<size> <hash>"`) grows accordingly, and `file_check` / `hash_check`
  / the mock's hash parsing must accept the 64-char form.
- Bump the saved-format version (the `"format": "q4e-conv-1"` string) to a new
  value (e.g. `q4e-conv-2`) so a v1 set is refused cleanly rather than
  half-parsed. The restore path already refuses on `format` mismatch — keep it.
- The fingerprint (`state_fingerprint()`) stays structurally identical — same
  inputs (model name, every tensor's name/type/shape/size + first/last 4 KiB,
  the `each_slot_buf` layout, `each_state` sizes) — only the hash function
  changes. A fingerprint mismatch must still refuse with an `ERROR` line and
  never overwrite the other model's set.

## Part 2 — rebase onto upstream + picture-input state

1. Fetch current upstream (`Megla123/Scream-P100`) and identify the commits
   since `20e8f0b`. Understand what the picture-input work added: the per-slot
   state it introduces (image embeddings / picture KV — read the new code, do
   not guess).
2. Rebase the persistence work (`b475a16`) onto current upstream `main`,
   resolving the conflicts in the six touched files (`q4e.cu`, `q4e_serve.cpp`,
   `q4e_serve.hpp`, `q4e_mock.cpp`, `gguf_min.hpp`, `serve/test_protocol.py`).
3. Extend the save/restore so a conversation's **picture state** is persisted
   alongside its tokens, K/V, recurrent states and checkpoints: it must be part
   of `conv_parts()`/`each_slot_buf()` enumeration (so `save_conv` writes it and
   `restore_conv` reads it back), and the fingerprint's layout section must
   include it so a set from an engine *without* picture support is refused.
4. Update the mock to save/restore the picture state too (or, if the mock has
   no picture path, state that explicitly and keep its protocol tests honest).

## Design rules

- **No new external dependencies.** SHA-256 is self-contained; the rebase pulls
  in only what upstream already has.
- **Reuse, don't re-invent.** `each_slot_buf`/`each_state` already enumerate the
  per-slot and recurrent state — the picture state belongs in the same
  enumeration, not a parallel path.
- **Fail-closed.** A v1 set under the new format, a fingerprint mismatch, a
  truncated file, a hash mismatch — each is refused with an `ERROR` line and
  the engine starts clean, and a mismatched set is never overwritten.

## Done gate (all of these, verified)

1. Build clean (`CUDA=/usr/local/cuda-12.4 bash engine-q4e/build.sh`; the
   pre-existing `-Wterminate` warnings are acceptable).
2. `python3 serve/test_protocol.py` → 18/18 (or more, with any new tests),
   including: a save/restore round-trip is byte-identical, a tampered file is
   refused (its hash differs), a v1 set is refused under the new format, and a
   model-B set is refused on fingerprint.
3. On the box, a GPU round-trip (restore then continue) reproduces the
   uninterrupted engine's output (greedy + one seeded sampled turn).
4. The picture-input state round-trips: after restore, a conversation with
   picture input continues identically to an uninterrupted run (this is the
   new coverage — the old patch silently dropped this state).
5. State the new manifest hash length + format string in your summary, and note
   the exact upstream commit the patch now applies cleanly to.

## How to work

SSH to `infer-p100` and edit `~/Scream-P100/engine-q4e/src/` in place (local
`main`, do not push). Build, run the protocol suite, and run the GPU round-trip
with the 768k profile. Write your summary — the SHA-256 swap, the rebase commit
target, the picture-state extension, and the verification evidence for all five
gates — as your final message. Do not claim a verification you did not run.
