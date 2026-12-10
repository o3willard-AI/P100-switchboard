# Generalizing the Model Switcher + q4e Persistence to a Reproducible Product

Status: draft for discussion. Owner: Stephen + Hephaestus. Scope: version-control
everything that today lives only on `infer-p100`, and make it installable on any
dual-P100 (32 GB VRAM) box with ≥60 GB RAM running Ubuntu.

## 0. Objective

A fresh dual-P100 Ubuntu box can `git clone` one repo, run one install script,
and get a working, switchable, KV-persistent inference box — with nothing
depending on hand-carried state on `infer-p100`.

## 1. Current state — what lives where

**In version control** (`o3willard-AI/model-switcher`, main @ `c125de6`):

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
  future `setup.sh` regeneration** (the integration gap found during deploy).
- Model weights — `/data/*.gguf` (q4e 35 G, flash-next 113 G, inkling2 19 G),
  source + integrity undocumented.

**Hardcoded `infer-p100` specifics:**

- Model registry (`qwen27b`/`q4e`/`flashnext`) + `/data/...` paths + ports
  (1234/8080/8081) in `app.py`.
- `~/Scream-P100` as the `run.sh` home.
- `state_dir` (`~/.model-switcher/state/q4e`).

## 2. Target state

- One repo (`model-switcher`) is the single source of truth: switcher, engine
  patch, install tooling, profile template, and a pinned manifest of third-party
  dependencies.
- `install.sh` on a fresh box runs the full path: prereq checks → clone pinned
  deps → apply patch → build engine → install Strata → download+verify weights →
  generate profiles → install switcher + service → self-test.
- The model registry is **config** (`models.yaml`), not code.

## 3. Repository strategy

**Recommendation: one repo.** The engine change is a diff (`q4e-kv-persistence.patch`)
against upstream; there is no need to fork and maintain a full engine repo. Keep
the patch in `model-switcher` and pin upstream by SHA.

Third-party deps pinned in an `install-manifest.yaml`:

- `Megla123/Scream-P100 @ bdb2f60` (engine source; our patch's base).
- `Niko1221/Strata @ c62d5e3` (harness; the serving wrapper that launches the engine).
- Weights are **not** versioned: the manifest lists source URL + SHA-256 per file;
  `install.sh` downloads and verifies.

This also sets up the "carve out pieces to donate upstream" goal: the generic
engine persistence is already a self-contained patch; the switcher orchestration
is ours; the manifest makes the boundary explicit.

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
  `Q4E_STATE_DIR` (the fix folded in, so a `setup.sh` regen can't drop it).

The generator is the one place that knows the engine↔Strata env contract (Strata's
engine spawn whitelists `profile.json["env"]`, dropping the parent process env —
see the deploy note). If Strata is ever fixed to inherit-and-override, the
generator is the single spot to change.

## 6. `install.sh` — the core deliverable

One script, idempotent, with a self-test at the end. Sections and the real
commands each wraps:

1. **Prereq check** — 2× GPU ≥16 GB (`nvidia-smi`), ≥60 GB RAM (`free -g`),
   Ubuntu (`lsb_release`), CUDA 12.x (`nvcc --version`), driver, `git`,
   `build-essential`, `g++-13`. Fail loudly with a precise message, don't guess.
2. **Deps** — clone `Scream-P100 @ bdb2f60` and `Strata @ c62d5e3` from the
   manifest (clean URLs, no token-in-URL — see credential rules).
3. **Engine** — `bash scripts/patch-q4e-kv-persistence.sh --build` (applies the
   patch idempotently, then runs `engine-q4e/build.sh` with `CUDA=...`).
4. **Strata** — place the pinned checkout in the model dir; run upstream's
   `setup.sh` (or our generator) for the profile.
5. **Weights** — download each GGUF per the manifest and verify SHA-256 before
   proceeding (data-integrity non-negotiable — see conventions).
6. **Profiles** — `scripts/gen-profile.py` writes `profile.json` (exe + env +
   `Q4E_STATE_DIR`).
7. **Switcher** — `pip install -r requirements.txt`, write `models.yaml` from a
   template with the local paths, `bash scripts/install-service.sh`.
8. **Self-test** — switch to each model and hit its `/health`; for the
   persistent engine, do one chat + stop + confirm a `q4e-state-2` save lands
   (the exact round-trip we ran live on `infer-p100`).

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
| `qwen27b` | Qwen3.8-27B (dense) | llama-server (systemd) | ~60 s load, full VRAM |
| `q4e` | Qwen4-35B-A3B (MoE) | q4e (our patched engine) | 3B active, experts offloaded to RAM+SSD; KV-persistent |
| `flashnext` | Flash-Next (UD-Q4_K_XL) | Strata harness | ~5 min load, 113 G on disk |

Open questions for Stephen:

- **Curated vs pluggable?** Do we ship a fixed set we test (the three above),
  or a fully generic registry any model can be added to by config? My lean:
  generic registry + a "known-good" list we certify; anything else is
  "best-effort."
- **Which MoE models?** The q4e offload design (RAM+SSD for inactive experts) is
  the class of models that *needs* the 60 GB RAM requirement. Candidates to
  certify: Qwen3.5-30B-A3B, Mixtral 8x7B, DeepSeek-V2-Lite, GLM MoE. Which do we
  actually want running in the fleet?
- **Dense ceiling?** A dense 27B Q4 fits; where's the line where a dense model
  needs the MoE/offload path instead?

## 8. System requirements — discussion

What we know today (from `infer-p100`):

- **GPU:** 2× Tesla P100-PCIE-16GB (Pascal, `sm_60`). No tensor cores; fp16 with
  caveats, no bf16 tensor ops. CUDA 12.x still targets Pascal (dropped in CUDA 13
  — worth flagging for future-proofing).
- **RAM:** 60 GB is the line because the MoE path offloads inactive experts to
  RAM. `infer-p100` is 58 GB — effectively at the boundary. Confirm whether the
  requirement is "≥60 GB" (headroom for the KV state + OS + a second model's
  state) or something softer.
- **Storage:** current weights are ~167 GB total (flash-next alone is 113 G).
  Fast storage (SSD) recommended for the KV state dir and MoE offload; the state
  save is CPU-bound by SHA-256 (~150 MB/s) today, so disk speed is not yet the
  bottleneck but matters as context grows.
- **Software:** Ubuntu (this box: 24.04-class kernel), CUDA 12.x, driver 580+,
  `g++-13` for the engine build, Python 3 + Flask for the switcher.
- **CPU:** enough to SHA-256 the KV state on save/restore (single-threaded ~150 MB/s
  observed).

Open questions:

- Is the target "exactly this class of box" (2× P100, 60 GB, Ubuntu) or a family
  (any 2×16 GB card pair, any ≥60 GB RAM)?
- Do we pin Ubuntu + CUDA versions, or support a range?

## 9. Performance requirements — discussion

What we measured live:

- **Load:** qwen27b ~60 s, q4e ~2–3 min, flashnext ~5 min.
- **KV save:** ~30 KB/position + ~66 MB/conversation; two ~6k-token conversations
  (683 MB) saved in ~4.5 s, restored in ~3.7 s (SHA-256 ~150 MB/s).
- **Shutdown budget:** ~20 s (Strata's own `QUIT` → second SIGTERM), i.e. ~3 GB
  (~90k saved positions) before a cut-off — a cut-off leaves the previous set
  intact (fail-safe).
- **Switch win:** the whole point of persistence — a switched-back model reads
  only the delta, not the full context (upstream `RESUME 6034 of 6060`).

Model choice directly drives these:

- Dense 27B: full VRAM resident, full re-prefill on every switch (no persistence
  benefit), ~60 s load.
- MoE 35B-A3B: offload (RAM+SSD pressure), delta prefill on switch (the
  persistence win), but slower cold load and RAM-hungry.

Open questions:

- Is there a target switch latency or RAM budget we're optimizing for (e.g.
  "sub-30 s switch for a 200k-token context")?
- Which model mix makes the 60 GB RAM + 32 GB VRAM envelope tight vs comfortable?

## 10. Decisions needed from Stephen

1. One repo vs split engine-fork repo (rec: one).
2. Curated model set vs generic registry (rec: generic registry + certified list).
3. Which MoE models to certify (beyond Qwen4-35B-A3B).
4. Whether "≥60 GB RAM" is the hard line, and the exact box family we target.
5. Whether to pin Ubuntu/CUDA versions or support a range.

## 11. Follow-up items (already flagged)

- Strata's engine spawn whitelists `profile.json["env"]` (drops parent env) —
  either fix upstream or keep the generator as the single workaround. File as a
  Strata issue.
- The engine's save/restore stderr (`restored from`, `REFUSED`, `saved`) isn't
  captured in `~/.model-switcher/q4e.log` — operators can't see persistence
  status from the normal log.
