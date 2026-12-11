# wi-psb-05: install.sh

Assignee: Mark. Repo: `o3willard-AI/P100-switchboard` (main). Decomposition task 4.

## Preamble

P100 Switchboard is a CLI-first switcher for a dual-P100 inference box (two
Tesla P100 16 GB = 32 GB VRAM). The generalization makes a fresh box installable
from version control. Tasks 1–3 are merged and give you the pieces this task
wires together:

- `models.yaml` + `app.py` — config-driven registry + `ModelManager` (task 1).
- `switchboard` CLI — `list`/`status`/`switch` with stable exit codes (task 2).
- `install-manifest.yaml` — pinned deps + weights (task 3).
- `scripts/gen-profile.py` — injects `exe` + `env.Q4E_STATE_DIR` into the
  engine's `profile.json` (task 3).
- `scripts/patch-q4e-kv-persistence.sh` — applies `patches/q4e-kv-persistence.patch`
  to the engine checkout and rebuilds it (`--build`). Already exists and is
  idempotent.
- `scripts/install-service.sh` + `systemd/model-switcher.service` — the systemd
  unit installer. Already exists; rename to the generalized name (below).

This task writes `install.sh`: the single idempotent script that takes a fresh
dual-P100 box to a working switchboard.

Repo layout: `app.py`, `models.yaml`, `cli.py`, `switchboard`, `install-manifest.yaml`,
`requirements.txt`, `scripts/`, `systemd/`, `patches/`, `tests/`, `docs/`.

Build/test: `python3 -m pytest tests/ -q` must stay green. The install script
itself is shell: verify with `bash -n install.sh` and (if available)
`shellcheck`.

Commit identity: `o3willard-AI <stephen.blankenship@gmail.com>`.

Clone/auth: clone with a clean URL; authenticate pushes with the GitHub PAT in
your local `otk.txt` (never a token-in-URL).

The reference box is `infer-p100` (192.168.101.16): the live Scream-P100
checkout (`~/Scream-P100`), the models (`/data/qwen4-35b-q4e`, `/data/flash-next`),
and the dense model (`~/models/Qwen3.8-27B-UD-Q5_K_M.gguf` + `~/llama.cpp-kmic`)
are all there to inspect.

## Initiation

Mark, you have no prior context on this repo. Implement `install.sh` end to end,
satisfy the DONE gate below, and paste the PR URL as your final message.

## Pull to head FIRST

```
git fetch origin && git checkout main && git pull --ff-only origin main
git checkout -b wi-psb-05
```

Never work on an existing or stale branch.

## The task

Write `install.sh` (idempotent — a step whose result is already present is
skipped, so it can be re-run after an interruption). It reads the pins from
`install-manifest.yaml` (parse it, do not hardcode the SHAs).

### Sections

1. **prereq** — fail loudly with a precise message, never guess:
   2× NVIDIA GPU ≥16 GB each (`nvidia-smi --query-gpu=memory.total`), ≥58 GB RAM
   (`free -g`), Ubuntu 24.04 (`lsb_release`), a CUDA 12.x toolkit (`nvcc --version`),
   driver branch 580 (`nvidia-smi`), `git`, `build-essential`, `g++-13`. If a
   check is missing, print exactly what is missing and exit non-zero.

2. **deps** — clone from the manifest (clean URLs, never a token-in-URL) and
   check out the pinned SHA: `Megla123/Scream-P100@bdb2f60`,
   `Niko1221/Strata@c62d5e3`, `Kmic-68/llama.cpp@83a7f08393c1fe25de2122b25d9adea11e44f636`.
   Put them under a fixed location (e.g. `~/Scream-P100` for the engine, so
   `paths.scream_p100` in `models.yaml` resolves) — or a `--prefix` the user can
   point anywhere, with the default matching the `models.yaml` paths.

3. **model setup (Scream-P100)** — run upstream's setup script for the two
   Scream-P100 models. Do NOT reimplement weight download or profile generation;
   `setup.sh` already downloads, SHA-256-checks, installs Strata, extracts the
   tokenizer, and writes `profile.json`, and is idempotent:

   ```
   bash setup.sh /data/qwen4-35b-q4e --model qwen4_35b
   bash setup.sh /data/flash-next --model q4_k_xl
   ```

   (Confirm these exact invocations against `setup.sh`'s own help on
   `infer-p100` — the model flags and data-dir names must match.)

4. **dense model (qwen27b)** — the `llama.cpp-kmic` path is separate from
   `setup.sh`: build `llama-server` from the pinned fork (the box builds it into
   `~/llama.cpp-kmic/build-opt/bin/llama-server` — mirror its build flags), and
   download `Qwen3.8-27B-UD-Q5_K_M.gguf` from the manifest and SHA-256-verify it.
   Install the `llama-server` systemd user unit the box uses (its `ExecStart` is
   the reference — copy it, do not invent a new flag set).

5. **engine patch + rebuild** — `bash scripts/patch-q4e-kv-persistence.sh --build`
   (applies the KV-persistence patch to the Scream-P100 checkout and rebuilds the
   engine).

6. **profile** — `python3 scripts/gen-profile.py --profile <DATA>/profile.json
   --exe <checkout>/engine-q4e/build/q4e --state-dir ~/.switchboard/state/q4e`
   (the FU-1 fix folded in).

7. **switcher** — `pip install -r requirements.txt`, write `models.yaml` from the
   shipped copy (adjust the `paths` to the install prefix), put `switchboard` on
   `PATH` (symlink into `~/.local/bin`), and install the systemd user unit.

8. **self-test** — a `--self-test` mode (not run by default) that switches each
   model in turn via `switchboard switch <id>` and checks its `/health`; for q4e,
   one chat, then switch away, and confirm a `q4e-state-2` save landed under
   `~/.switchboard/state/q4e`.

### Service rename

The generalized runtime name is `switchboard`, not `model-switcher`. Rename
`systemd/model-switcher.service` → `systemd/switchboard.service` and update
`scripts/install-service.sh` to install `switchboard.service`. Keep the unit's
behaviour (persistent user unit, `ExecStart` running `app.py`); only the name
changes.

### Notes

- Do not modify `app.py`/`cli.py`/`models.yaml` logic; this task only wires them
  together.
- The self-test's model loads take minutes each — that part is the integrator's
  fresh-install proof, not yours to run here. Your DONE gate is that the script
  is correct and its non-destructive sections run cleanly.

## DONE gate

- `bash -n install.sh` is clean (and `shellcheck` if available).
- The prereq, deps, profile, and switcher sections run cleanly (the destructive
  model-loading sections are correct by inspection).
- `systemd/switchboard.service` + the updated `scripts/install-service.sh` are in
  place; the unit still runs `app.py`.
- `python3 -m pytest tests/ -q` is green.
- Paste the PR URL as your final message.
