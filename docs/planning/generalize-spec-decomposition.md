# P100 Switchboard — Generalization: Spec + Decomposition

Status: ready for Stephen's approval. Owner: Hephaestus. Implementers: Mark
(mid), Mike (mechanical). Sergey (tricky) only if FU-1's upstream fix is pulled
into scope — it is not, by default.

## Part 1 — Spec

### 1.1 Config-driven model registry (`models.yaml`)

Replace the hardcoded `MODELS` dict in `app.py` with a YAML file. Full schema:

```yaml
paths:
  scream_p100: "~/Scream-P100"     # run.sh home (the engine checkout)
  data_root: "/data"               # model data dirs live under here

models:
  qwen27b:
    name: "Qwen3.8-27B (Q5_K_M)"
    kind: systemd                  # systemd | process-group
    start: ["systemctl", "--user", "start", "llama-server"]
    stop:  ["systemctl", "--user", "stop", "llama-server"]
    port: 1234
    health_path: "/health"
    load_timeout_s: 180
  q4e:
    name: "Qwen4-35B-A3B (q4e)"
    kind: process-group
    start: ["bash", "run.sh", "{data_root}/qwen4-35b-q4e", "--port", "8080", "--host", "0.0.0.0"]
    stop: null                     # null => killpg of the tracked group
    port: 8080
    health_path: "/health"
    load_timeout_s: 360
    state_dir: "~/.switchboard/state/q4e"   # Q4E_STATE_DIR wiring (FU-1 interim)
    stop_grace_s: 30
  flashnext:
    name: "Flash-Next 125B (UD-Q4_K_XL)"
    kind: process-group
    start: ["bash", "run.sh", "{data_root}/flash-next", "--port", "8081", "--host", "0.0.0.0"]
    stop: null
    port: 8081
    health_path: "/health"
    load_timeout_s: 360
```

Semantics (documented + tested, not implied):

- `{data_root}` and `{paths.*}` resolve through one resolver; no hardcoded
  absolute paths in code.
- `kind: systemd` → run the `start`/`stop` argv as given. `kind: process-group`
  → launch via `setsid` (own process group), stop via `killpg` of the tracked
  group (SIGTERM, then SIGKILL after `stop_grace_s`, default 5).
- `state_dir` (optional, process-group only) → pass `Q4E_STATE_DIR` into the
  child env for that model only; a model without it gets the plain inherited
  env (so the var never leaks into a sibling model).
- `load_timeout_s` is the `/health` poll deadline for that model.

### 1.2 CLI (`switchboard`)

Primary interface (the web UI stays as a secondary convenience, not the
documented path). Subcommands:

- `switchboard list` — one line per model: `id name kind port running|stopped`.
- `switchboard status` — current model, health, per-model status (mirrors the
  existing `/api/status` payload).
- `switchboard switch <id>` — stop current, start target, block until healthy or
  timeout; print the resulting status.

Exit codes: `0` ok, `1` unknown model, `2` could-not-free-port, `3` health
timeout. Output is plain text (parseable), no TUI/colors.

### 1.3 Profile generator (`scripts/gen-profile.py`)

Writes `profile.json` for a model. Outputs `exe` (the built engine binary path)
and `env` (`Q4E_SLOT_CTX`, `Q4E_KV_KEEP_TIER_MIB`, `Q4E_KV_MIN_CACHE`, **and**
`Q4E_STATE_DIR`). This is the single owner of the engine↔Strata env contract —
Strata's engine spawn whitelists `profile.json["env"]` and drops the parent
process env, so `Q4E_STATE_DIR` must be written here (the FU-1 interim fix, so a
`setup.sh` regen can never drop it).

### 1.4 Install manifest (`install-manifest.yaml`)

Pinned third-party deps + weights (SHA-256 verified on download):

- `Megla123/Scream-P100 @ bdb2f60` — engine source (our patch's base).
- `Niko1221/Strata @ c62d5e3` — the serving wrapper.
- `llama.cpp-kmic` fork — the `llama-server` for Qwen3.8-27B (pin fork + commit).
- weights — per-file source URL + SHA-256.

### 1.5 `install.sh`

Idempotent, eight sections + a self-test:

1. **prereq check** — 2× GPU ≥16 GB, ≥58 GB RAM, Ubuntu 24.04, CUDA 12.x,
   driver 580, `git`, `build-essential`, `g++-13`. Fail loudly, don't guess.
2. **deps** — clone Scream-P100, Strata, and the llama.cpp-kmic fork from the
   manifest (clean URLs, no token-in-URL).
3. **engine** — apply `patches/q4e-kv-persistence.patch`, build
   (`engine-q4e/build.sh`).
4. **Strata** — place the pinned checkout; run upstream `setup.sh` (or the
   generator) for the profile.
5. **weights** — download per manifest + SHA-256 verify before proceeding.
6. **profiles** — `scripts/gen-profile.py` writes `profile.json`.
7. **switcher** — `pip install -r requirements.txt`, write `models.yaml` from a
   template, install the CLI + `switchboard.service`.
8. **self-test** — `switchboard switch` each model + `/health`; for q4e, one
   chat + stop + confirm a `q4e-state-2` save lands (the round-trip proven live
   on infer-p100).

Fresh-install rigor: the self-test must run verbatim on a pristine target
(reset the state dir first), never against pre-existing state.

### 1.6 FU-1 + FU-2

- **FU-1** (Strata env-whitelist): the interim fix is the generator (§1.3).
  The upstream fix (inherit-and-override at the spawn site) is a **Strata
  donation follow-up, not a build blocker** — defer it.
- **FU-2** (engine stderr → log): route the engine's stderr into the log tee so
  `restored from` / `REFUSED` / `saved` are visible in `~/.switchboard/q4e.log`.
  In scope for the build — the self-test should be able to read the log, not
  just the state dir.

### 1.7 Pinned stack + horizon

CUDA 12.x (12.4 tested / 12.9 ceiling) + driver 580 + Ubuntu 24.04. Support
horizon ~mid-2028 (Pascal EOL). Already in the README; the generalized install
asserts these in the prereq check.

## Part 2 — Decomposition

Sequential with one parallel branch. Each task has a hard `[DONE]` gate and is
independently verifiable.

| # | Task | Agent | Depends on | [DONE] gate |
|---|------|-------|-----------|-------------|
| 1 | Config-driven registry: `models.yaml` schema + `app.py` refactor + tests | Mark | — | 3 models in YAML, `app.py` loads them, `pytest` green |
| 2 | CLI: `switchboard` list/status/switch + tests | Mark | 1 | subcommands work against the config-driven manager, exit codes correct |
| 3 | Manifest + profile generator: `install-manifest.yaml` + `gen-profile.py` | Mike | — | `gen-profile.py` emits a valid `profile.json` with `Q4E_STATE_DIR`; manifest validates |
| 4 | `install.sh`: eight sections + self-test wiring | Mark | 1, 2, 3 | script runs all sections + self-test on infer-p100 |
| 5 | FU-2: engine stderr → log tee | Mark | 4 | save/restore lines visible in `~/.switchboard/q4e.log` |
| 6 | Fresh-install proof on a pristine target | Hephaestus | 4, 5 | install runs verbatim + self-test green |
| 7 | Docs: README/RUN rewrite (CLI-first, dropped inkling2, horizon) | Hephaestus + Stephen | 6 | README/RUN truthful against the shipped build |

Sequencing notes:

- Task 3 (Mike) has no dependency on 1/2 — run it **in parallel** with them.
- Tasks 1 → 2 are the "logic then UI" split of the switcher refactor: the
  config-driven manager first, the CLI on top.
- Task 5 (FU-2) lands after the install path (4) because it depends on the real
  log tee, not the mocks.
- Docs (7) fold to the very end — Stephen's call: things change during the
  build, conclude all documentation once at the end.

Deferred (not in the build): **all upstream contributions** — the engine
KV-persistence patch donation and FU-1's upstream Strata fix — until the build
is proven through real-world use.

## Resolved (Stephen, 2026-12-10)

1. Agent mapping approved (Mark 1/2/4/5, Mike 3, Hephaestus 6).
2. Task 3 runs in parallel with 1+2.
3. Defer ALL upstream contributions until proven through real-world use — the
   generator is the shipped interim for FU-1.
