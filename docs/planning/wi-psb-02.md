# wi-psb-02: Install manifest + profile generator

Assignee: Mike. Repo: `o3willard-AI/P100-switchboard` (main). Decomposition task 3
(runs in parallel with task 1 — task 1 is already merged, so this is now the
only one in flight).

## Preamble

P100 Switchboard is a CLI-first switcher for a dual-P100 inference box (two
Tesla P100 16 GB = 32 GB VRAM). The generalization makes a fresh box installable
from version control: an `install.sh` will clone the pinned dependencies, build
the engine, download the weights, generate the model's `profile.json`, and
install the switcher. This task builds the two data/script pieces the install
path needs: the manifest of pinned dependencies + weights, and the generator
that writes the engine's `profile.json` with the persistence directory wired in.

Repo layout: `app.py` + `models.yaml` (the switcher, done in task 1),
`requirements.txt`, `scripts/`, `docs/`, `patches/`. You are adding two files:
`install-manifest.yaml` (repo root) and `scripts/gen-profile.py`.

Build/test: there is no test suite for these two files yet; the DONE gate below
is the verification (a Python one-liner must parse the manifest, and
`gen-profile.py` must produce the expected `profile.json`). Commit identity:
`o3willard-AI <stephen.blankenship@gmail.com>`. Clone with a clean URL, push
with the GitHub PAT in your local `otk.txt` (never a token-in-URL).

The box you can inspect is `infer-p100` (192.168.101.16); ssh as `sblanken` with
the lab password. The models and the engine's `profile.json` live there.

## Initiation

Mike, you have no prior context on this repo. Implement both files end to end,
satisfy the DONE gate below, and paste the PR URL as your final message.

## Pull to head FIRST

```
git fetch origin && git checkout main && git pull --ff-only origin main
git checkout -b wi-psb-02
```

Never work on an existing or stale branch.

## The task

### 1. `install-manifest.yaml`

Define the pinned third-party dependencies and the model weights. Schema:

```yaml
deps:
  - name: Scream-P100
    url: https://github.com/Megla123/Scream-P100.git
    sha: bdb2f60
    purpose: engine source (the base our q4e KV-persistence patch applies to)
  - name: Strata
    url: https://github.com/Niko1221/Strata.git
    sha: c62d5e3
    purpose: serving wrapper that launches the engine and owns the env whitelist
  - name: llama.cpp-kmic
    url: https://github.com/Kmic-68/llama.cpp.git
    sha: 83a7f08393c1fe25de2122b25d9adea11e44f636
    purpose: llama-server for the dense Qwen3.8-27B (MTP speculative decoding)

weights:
  - model: qwen27b
    files:
      - url: <huggingface url>
        sha256: <hash>
  - model: q4e
    files:
      - url: <huggingface url>
        sha256: <hash>
      - url: <huggingface url>
        sha256: <hash>
  - model: flashnext
    files:
      - url: <huggingface url>
        sha256: <hash>
```

The `deps` section above is complete and correct — use it verbatim. For the
`weights` section, discover the files on `infer-p100`:

- qwen27b: `/home/sblanken/models/Qwen3.8-27B-UD-Q5_K_M.gguf` (one file).
- q4e: `/data/qwen4-35b-q4e/models/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf`
  and `-00002-of-00002.gguf` (two files).
- flashnext: find the `.gguf` files under `/data/flash-next/models/`.

For each file, record its **SHA-256** (run `sha256sum` on the box; the big files
take minutes, run it in the background) and its **Hugging Face source URL**. The
models are Unsloth's GGUF quantizations — verify the exact repo and file name
before writing it (do not guess a URL). If you cannot determine a source URL
with confidence, leave a clear `# TODO: source url` comment with the filename
and hash rather than a wrong URL.

### 2. `scripts/gen-profile.py`

A small, idempotent script that ensures the engine's `profile.json` carries the
two things the install path must inject, and leaves everything else untouched.
Strata's engine spawn builds the engine's environment from `profile.json["env"]`
(a whitelist) and drops the parent process env, so the persistence directory
**must** be written into `profile.json["env"]` — this script is the single owner
of that contract.

Interface:

```
python3 scripts/gen-profile.py --profile PATH --exe PATH --state-dir PATH
```

Behaviour:

- Load the existing `profile.json` (JSON object); if it is missing, fail with a
  clear message (setup.sh should have created it first).
- Set `exe` to the `--exe` value.
- Set `env.Q4E_STATE_DIR` to the `--state-dir` value, preserving every other
  `env` key and defaulting the q4e engine constants when the key is absent:
  `Q4E_SLOT_CTX` = `"8192"`, `Q4E_KV_KEEP_TIER_MIB` = `"1500"`,
  `Q4E_KV_MIN_CACHE` = `"20480"`.
- Write the result back (pretty-printed, 2-space indent), preserving all other
  top-level keys (`tokenizer`, `model_name`, `family`, `port`, `gpu`, `drafting`,
  `lib_dirs`, `cwd`, `log`, `args`, `reasoning_effort`, ...).
- Idempotent: running it twice produces the same file.
- No dependencies beyond the standard library (read the args with `argparse`,
  not a new package).

For reference, this is the real `profile.json` on `infer-p100`
(`/data/qwen4-35b-q4e/profile.json`); use its shape, but note its
`env.Q4E_STATE_DIR` currently points at the old `~/.model-switcher` path — the
generalized value is `~/.switchboard/state/q4e`:

```json
{
  "tokenizer": "/data/qwen4-35b-q4e/prep/tokenizer",
  "model_name": "qwen4-35b-a3b-ud-q4_k_xl",
  "family": "qwen4",
  "port": 8080,
  "gpu": "0,1",
  "drafting": "mtp",
  "lib_dirs": [],
  "exe": "/home/sblanken/Scream-P100/engine-q4e/build/q4e",
  "cwd": "/home/sblanken/Scream-P100/engine-q4e",
  "log": "/data/qwen4-35b-q4e/logs/q4e.log",
  "args": ["--native", "/data/qwen4-35b-q4e/models/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf", "--mtp", "nextn", "--draft-vocab", "/home/sblanken/Scream-P100/engine/data/draft_vocab_sl.bin", "--max-context", "786432", "--spec", "2", "--lookup", "15", "--conversation-cache-mib", "0", "--batch", "4"],
  "env": {
    "Q4E_SLOT_CTX": "8192",
    "Q4E_KV_KEEP_TIER_MIB": "1500",
    "Q4E_KV_MIN_CACHE": "20480",
    "Q4E_STATE_DIR": "/home/sblanken/.model-switcher/state/q4e"
  },
  "reasoning_effort": "low"
}
```

## DONE gate

- `install-manifest.yaml` parses as YAML; the `deps` section matches the three
  entries above verbatim; the `weights` section lists every `.gguf` file for the
  three models with a SHA-256 (and a source URL or a clear `# TODO` comment).
- `python3 scripts/gen-profile.py --help` works; running it on a copy of the
  reference `profile.json` sets `exe` and `env.Q4E_STATE_DIR` to the given values,
  preserves every other key, and is idempotent.
- Paste the PR URL as your final message.
