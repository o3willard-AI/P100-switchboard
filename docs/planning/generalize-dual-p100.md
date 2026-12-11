# Generalizing the P100 Switchboard + q4e Persistence to a Reproducible Product

Status: draft for discussion. Owner: Stephen + Hephaestus. Scope: version-control
everything that today lives only on `infer-p100`, and make it installable on any
dual-P100 (32 GB VRAM) box with ≥60 GB RAM running Ubuntu.

## 0. Objective

A fresh dual-P100 Ubuntu box can `git clone` one repo, run one install script,
and get a working, switchable, KV-persistent inference box — with nothing
depending on hand-carried state on `infer-p100`.

## 1. Current state — what lives where

**In version control** (`o3willard-AI/P100-switchboard`, main @ `c125de6`):

- `app.py` — the switcher (Flask, `:9000`); model registry hardcoded in `MODELS`.
- `patches/q4e-kv-persistence.patch` — the engine patch vs `Megla123/Scream-P100@bdb2f60`.
- `scripts/patch-q4e-kv-persistence.sh`, `scripts/patch-inkling-host.sh`,
  `scripts/install-service.sh`.
- `systemd/model-switcher.service`.
- `tests/q4e-persistence/` (`gpu_roundtrip.py`, `pics_e2e.py`, `make_model_b.py`).
- `README.md`, `RUN.md`, `requirements.txt`.

**Not in version control** (machine-only / third-party):

- The Scream-P100 engine checkout (`~/Scream-P100`, origin `Megla123/Scream-P100`)
  — our fork is the *patch*, applied to the machine's working tree.
- The Strata harness (`Niko1221/Strata @ c62d5e3`, installed as
  `/data/qwen4-35b-q4e/strata-v0.2.9`).
- `profile.json` (`/data/qwen4-35b-q4e/profile.json`) — hand-written, machine-specific
  (`exe` path + `env` whitelist).
- The `Q4E_STATE_DIR` fix — hand-edited into `profile.json["env"]`; **lost on a
  future `setup.sh` regeneration** (see FU-1).
- Model weights — `/data/*.gguf` and `~/models/*.gguf`, source + integrity
  undocumented.

**Hardcoded `infer-p100` specifics:**

- Model registry (`qwen27b`/`q4e`/`flashnext`) + `/data/...` paths + ports
  (1234/8080/8081) in `app.py`.
- `~/Scream-P100` as the `run.sh` home.
- `state_dir` (`~/.model-switcher/state/q4e`).

## 2. Target state

- One repo (`P100-switchboard`) is the single source of truth: switcher, engine
  patch, install tooling, profile template, and a pinned manifest of third-party
  dependencies.
- `install.sh` on a fresh box runs the full path: prereq checks → clone pinned
  deps → apply patch → build engine → install Strata → download+verify weights →
  generate profiles → install switcher + service → self-test.
- The model registry is **config** (`models.yaml`), not code.
- **CLI-first:** the primary interface is a command line (`switchboard switch
  <id>`, `switchboard status`, `switchboard list`). The web page is a
  secondary convenience, not the lowest common denominator — every consumer can
  run a CLI; not every consumer runs a browser.

## 3. Repository strategy

**Recommendation: one repo.** The engine change is a diff (`q4e-kv-persistence.patch`)
against upstream; there is no need to fork and maintain a full engine repo. Keep
the patch in `P100-switchboard` and pin upstream by SHA.

Third-party deps pinned in an `install-manifest.yaml`:

- `Megla123/Scream-P100 @ bdb2f60` (engine source; our patch's base).
- `Niko1221/Strata @ c62d5e3` (harness; the serving wrapper that launches the engine).
- `ggml-org/llama.cpp` Kmic P100 fork (the `llama-server` that serves Qwen3.8-27B)
  — pin the fork + commit used on `infer-p100`.
- Weights are **not** versioned: the manifest lists source URL + SHA-256 per file;
  `install.sh` downloads and verifies.

Donation is deferred until the build is proven in real-world use (Stephen,
2026-12-10). When it is: the generic engine persistence is already a
self-contained patch; the switcher orchestration stays ours; the manifest makes
the boundary explicit.

## 4. Config-driven model registry

Move `MODELS` from `app.py` into `models.yaml`. Schema per model:

```yaml
q4e:
  name: Qwen4-35B-A3B (q4e)
  kind: process-group          # systemd | process-group
  start: ["bash", "run.sh", "{data_dir}", "--port", "8080", "--host", "0.0.0.0"]
  stop: null                   # null => killpg of tracked group
  port: 8080
  health_path: /health
  load_timeout_s: 360
  state_dir: "~/.model-switcher/state/q4e"   # optional: Q4E_STATE_DIR wiring
  stop_grace_s: 30             # optional
```

`{data_dir}` resolves from a top-level `paths` block (see §6), so nothing is
hardcoded. This makes "which models do we switch" a config decision, not a code
change — which is exactly the question to settle in §7.

## 5. `profile.json` generation

Today `profile.json` is hand-written and machine-specific, and the
`Q4E_STATE_DIR` entry was hand-edited in (fragile). Replace both with a generator,
`scripts/gen-profile.py`, that writes:

- `exe` — the built engine binary path (from the manifest's build location).
- `env` — `Q4E_SLOT_CTX`, `Q4E_KV_KEEP_TIER_MIB`, `Q4E_KV_MIN_CACHE`, **and**
  `Q4E_STATE_DIR` (the FU-1 fix folded in, so a `setup.sh` regen can't drop it).

The generator is the one place that knows the engine↔Strata env contract (Strata's
engine spawn whitelists `profile.json["env"]`, dropping the parent process env —
see FU-1). If Strata is ever fixed to inherit-and-override, the generator is the
single spot to change.

## 6. `install.sh` — the core deliverable

One script, idempotent, with a self-test at the end. Sections and the real
commands each wraps:

1. **Prereq check** — 2× GPU ≥16 GB (`nvidia-smi`), ≥58 GB RAM (`free -g`),
   Ubuntu (`lsb_release`), CUDA 12.x (`nvcc --version`), driver, `git`,
   `build-essential`, `g++-13`. Fail loudly with a precise message, don't guess.
2. **Deps** — clone `Scream-P100 @ bdb2f60`, `Strata @ c62d5e3`, and the
   `llama.cpp-kmic` fork from the manifest (clean URLs, no token-in-URL).
3. **Engine** — `bash scripts/patch-q4e-kv-persistence.sh --build` (applies the
   patch idempotently, then runs `engine-q4e/build.sh` with `CUDA=...`).
4. **Strata** — place the pinned checkout in the model dir; run upstream's
   `setup.sh` (or our generator) for the profile.
5. **Weights** — download each GGUF per the manifest and verify SHA-256 before
   proceeding (data-integrity non-negotiable).
6. **Profiles** — `scripts/gen-profile.py` writes `profile.json` (exe + env +
   `Q4E_STATE_DIR`).
7. **Switcher** — `pip install -r requirements.txt`, write `models.yaml` from a
   template with the local paths, install the CLI + service
   (`bash scripts/install-service.sh`).
8. **Self-test** — `switchboard switch` each model and hit its `/health`; for
   the persistent engine, do one chat + stop + confirm a `q4e-state-2` save lands
   (the exact round-trip run live on `infer-p100`).

Fresh-install rigor (per convention): the self-test must prove the path **verbatim
on a pristine target** — reset the target's state dir and re-run, not against
pre-existing state.

## 7. Generalized model set — discussion

The registry is config-driven, so "support" becomes "what do we document and test
as known-good," not "what's hardcoded." A model is switchable if it:

1. fits 32 GB VRAM under its quantization/offload strategy;
2. has a start/stop mechanism the switcher understands (`systemd` or a launch
   script under a `setsid` process group);
3. serves a health endpoint.

Current known-good set:

| ID | Model | Engine | Notes |
|----|-------|--------|-------|
| `qwen27b` | Qwen3.8-27B (dense, Q5_K_M) | `llama-server` — **`llama.cpp-kmic` fork** (P100 fork + MTP) | ~60 s load, full VRAM, KV-cache q4_0, flash-attn, MTP speculative decoding |
| `q4e` | Qwen4-35B-A3B (MoE) | q4e (our patched engine) | 3B active, experts offloaded to RAM+SSD; KV-persistent |
| `flashnext` | Flash-Next 125B (UD-Q4_K_XL) | Strata harness | ~5 min load, 113 G on disk |

**Qwen3.8-27B note (resolved):** the 27B dense model is *not* served by
Scream-P100 (no engine there for it). It is served by `llama.cpp-kmic`, a
third-party P100-optimized llama.cpp fork, running `llama-server` with a tuned
flag set: `-ngl 99` (all layers on GPU), `-fa 1` (flash attention), KV-cache
quantized to `q4_0`, and **MTP speculative decoding** (`--spec-type draft-mtp`,
draft model also on GPU). That MTP draft is the main reason it "responds very
quickly" despite being dense. We did not write an engine for it; we found an
optimized server and tuned its config (the systemd unit is ours).

**Cross-server switching (resolved):** the switcher already abstracts the
heterogeneous boundary — `kind: systemd` (llama-server) vs `kind: process-group`
(Strata/Scream-P100), distinct ports, distinct health paths, per-model load
timeouts, and the **VRAM-idle wait** (wait for VRAM to fall below the threshold
before starting the target, because Strata closes its port *before* releasing
VRAM — starting too early would OOM). The KV persistence (delta prefill) is the
one *per-engine* optimization and is currently **q4e-only**: llama-server has its
own slot save/restore (`--slot-save`/`--slot-restore` + `/slots`) that we have
**not** wired into the switcher, so `qwen27b` still re-prefills fully on switch.
Wiring that is a natural next optimization.

Open questions for Stephen:

- **Curated vs pluggable?** Ship a fixed tested set, or a generic registry with a
  certified list? My lean: generic registry + certified list.
- **Which MoE models?** Resolved: none for now. The q4e engine is
  arch-specific to Qwen4-35B-A3B, and every same-family candidate (Qwen3-30B-A3B,
  Qwen3-Next-80B-A3B) is older and less capable despite comparable-or-higher
  parameter counts. Revisit when a frontier-class curated MoE appears that fits
  the 32 GB VRAM + offload envelope."
- **Dense ceiling?** A dense 27B Q4/Q5 fits; where's the line where a dense model
  needs the offload path?

## 8. System requirements — discussion

What we know today (from `infer-p100`):

- **GPU:** 2× Tesla P100-PCIE-16GB (Pascal, `sm_60`). No tensor cores; fp16 with
  caveats, no bf16 tensor ops. CUDA 12.x still targets Pascal (dropped in CUDA 13
  — flag for future-proofing).
- **RAM:** recommend **58–60 GB**; we have not measured the real floor, so state
  the recommendation, not a hard minimum. `infer-p100` is 58 GB and runs the MoE
  offload comfortably. The MoE path is what *drives* the requirement — inactive
  experts live in RAM+SSD.
- **Storage:** measured from `infer-p100` (single 400 GB disk, 226 GB used):
  - weights — qwen27b 19 G, q4e 35 G, flash-next 113 G ≈ **167 G**
    (inkling2 dropped entirely — its reasoning was out of control for coding);
  - OS + CUDA 12.4 + build toolchain ≈ **40 G**;
  - KV state ≈ 2–3 G per full context.
  - Real minimum (three models) ≈ **210 G**; **recommend 400 G** for headroom.
    Higher than a naive 175 G estimate because flash-next alone is 113 G.
- **Software (pinned by NVIDIA's Pascal deprecation, not our choice):** CUDA
  ≤ 12.9 (12.9 is the last toolkit that targets Pascal; 13.0 drops sm_60/6.1),
  driver **branch 580** (the final branch supporting pre-CC-7.5 GPUs, LTS through
  ~mid-2028), Ubuntu 24.04 (kernel 6.8), `g++-13`, Python 3 + Flask. There is
  effectively no "range": Pascal's EOL caps both the toolkit and the driver.
- **P100-specific:** this whole repo is optimized around the 2× P100. A different
  card family (different VRAM, tensor cores, architecture) gets its **own repo** —
  do not stretch this one to cover it.

Open question: do we pin Ubuntu + CUDA versions, or support a range?

## 9. Performance requirements — discussion

Measured live on `infer-p100`:

- **Load:** qwen27b ~60 s, q4e ~2–3 min, flashnext ~5 min.
- **KV save:** ~30 KB/position + ~66 MB/conversation; two ~6k-token conversations
  (683 MB) saved in ~4.5 s, restored in ~3.7 s.
- **Per-64 K context (the number to publish):** 64 K positions ≈ **~2 GB** (KV at
  ~30 KB/position + ~66 MB conversation overhead) ⇒ **~13 s on switch-off
  (save)** and **~11 s on switch-on (restore)**. Bottleneck is the CPU's SHA-256
  at ~150 MB/s — *not* the disk (923 MB/s sequential write measured; the box's
  disk is a QEMU virtio disk backed by the host's M.2 SSD). So a faster SSD buys
  little while the save is single-threaded SHA-256; parallelizing the hash is the
  real lever.
- **Shutdown budget:** ~20 s (Strata's own `QUIT` → second SIGTERM), i.e. ~3 GB
  (~90k saved positions) before a cut-off — a cut-off leaves the previous set
  intact (fail-safe).
- **Switch win:** the whole point of persistence — a switched-back model reads
  only the delta, not the full context (upstream `RESUME 6034 of 6060`).

Model choice directly drives these:

- Dense 27B: full VRAM resident, full re-prefill on every switch (no persistence
  benefit until llama-server slot save/restore is wired), ~60 s load.
- MoE 35B-A3B: offload (RAM+SSD pressure), delta prefill on switch (the
  persistence win), but slower cold load and RAM-hungry.

Open questions:

- Is there a target switch latency or RAM budget?
- Which model mix makes the 58 GB RAM / 32 GB VRAM envelope comfortable vs tight?

## 10. Decisions

Resolved by Stephen (2026-12-10):

1. Drop Inkling 2 Mini entirely (reasoning out of control for coding work).
2. RAM: recommend 58–60 GB, no hard minimum (floor unmeasured).
3. Storage: calculate and publish the real numbers (≈210 G all-in, recommend
   400 G); P100-specific — different cards get a different repo.
4. Publish per-64 K save/restore seconds so users can budget the harness context
   window.
5. CLI-first switching (web page is secondary).
6. Spec FU-1 and FU-2 (done — `docs/backlog/deployment-follow-ups.md`).
7. One repo (not split) — the engine change stays a patch, donate it upstream.
8. Generic registry + a certified list.
9. No new MoE models now — candidates are older/less capable; revisit frontier
   MoEs as they emerge.
10. Rename the public repo to `P100-switchboard` (telephone-switchboard homage).

Still open:

11. (Resolved) Pin CUDA 12.x (12.4 tested, 12.9 ceiling) + driver 580 + Ubuntu
    24.04. No range — Pascal's deprecation already caps the toolkit and driver.

## 11. Follow-up items

Spec'd in `docs/backlog/deployment-follow-ups.md`:

- **FU-1** — Strata's engine spawn whitelists `profile.json["env"]` (drops parent
  env). Fix upstream (inherit-and-override) or keep the generator workaround.
- **FU-2** — the engine's save/restore stderr (`restored from`, `REFUSED`,
  `saved`) isn't captured in `~/.model-switcher/q4e.log`.
