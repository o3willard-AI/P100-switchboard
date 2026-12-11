#!/usr/bin/env bash
# install.sh — take a fresh dual-P100 box from version control to a working
# switchboard.
#
#   bash install.sh                      # every section except the self-test
#   bash install.sh --self-test          # everything, then the model self-test
#   bash install.sh --only prereq        # one section (see --help)
#   bash install.sh --dry-run --only deps
#
# Idempotent: every step checks its own result first, so an interrupted run is
# resumed by running it again. Nothing is guessed: a missing prerequisite, a
# checkout that is not at its pin, or a download that does not hash to the
# manifest stops the run and says why.
#
# Every pin comes from install-manifest.yaml — no SHA, URL or weight hash is
# written down in this file.
#
# Sections (in order):
#   prereq    2x P100 (>=16 GB each), >=58 GB RAM, Ubuntu 24.04, CUDA 12.x,
#             driver 580, git/build-essential/g++-13
#   deps      the pinned checkouts from install-manifest.yaml
#   models    upstream setup.sh for the two Scream-P100 models (weights, Strata,
#             tokenizer, profile.json) + the low-RAM split engine they need
#   dense     llama-server from the pinned fork, the 27B GGUF, its unit
#   engine    patches/q4e-kv-persistence.patch + the engine-q4e rebuild
#   profile   scripts/gen-profile.py: exe + env.Q4E_STATE_DIR in profile.json
#   switcher  requirements, models.yaml, the switchboard CLI and its unit
#   selftest  (opt-in) switch every model, one q4e chat, confirm the save
#
# Values below were read off the reference box (infer-p100) or out of its build
# caches rather than invented — the ones that look arbitrary are not:
#   * the two Scream-P100 models use upstream's own invocations. `--model
#     qwen4_35b` selects the q4e engine by default (setup.sh's own case
#     statement), `--model q4_k_xl` selects split. flash-next additionally needs
#     `--ram 64`: setup.sh documents that for a 64 GB machine, and this class of
#     box has 58 GiB, which makes setup.sh name the low-RAM engine
#     build-32g/split/strata-split-2. setup.sh builds no engines itself
#     ("everything the engine needs besides itself — run build.sh first"), so
#     the models section runs `bash build.sh --32g` first.
#   * Strata is installed by setup.sh into DATA/strata-v0.2.9 and setup.sh
#     itself refuses a Strata checkout that is not the pinned commit; run.sh
#     defaults to that path, so install.sh verifies that checkout against the
#     manifest instead of keeping a second copy somewhere nothing would run.
#   * the Scream/q4e engines are built with CUDA 12.4 and g++-13:
#     scripts/toolchain.sh refuses a host compiler newer than the toolkit
#     accepts (12.0-12.3 take gcc 12 at most), and the box has both 12.0 (on
#     PATH) and 12.4, which is why the engine builds pin CUDA explicitly.
#   * llama.cpp-kmic is built with nvcc from PATH and g++-12, as its
#     build-opt/CMakeCache.txt records (nvcc 12.0 refuses gcc 13).
#   * the q4e save lands as <state dir>/state/index plus state/conv-<n>/manifest
#     whose first line is `format=q4e-conv-2`; that marker is what the self-test
#     checks for.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANIFEST="$REPO_DIR/install-manifest.yaml"
PYTHON=${PYTHON:-/usr/bin/python3}
PREFIX="$HOME"
DATA_ROOT="/data"
BIN_DIR="$HOME/.local/bin"
RUNTIME_ROOT="$HOME/.switchboard"
SECTIONS_ALL=(prereq deps models dense engine profile switcher)
SELF_TEST=0
NO_SERVICE=0
DRY_RUN=0
ALLOW_UNVERIFIED_WEIGHTS=0
ONLY=""
SKIP=""

say()  { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
ok()   { printf '   ok: %s\n' "$*"; }
warn() { printf '   warn: %s\n' "$*" >&2; }
todo() { printf '   skip: %s\n' "$*"; }
die()  { printf 'install: %s\n' "$*" >&2; exit 1; }
run()  { if [[ $DRY_RUN -eq 1 ]]; then printf '   would run: %s\n' "$*"; else "$@"; fi; }
# For the lines that report the result of a `run`: in a dry run nothing happened,
# so say so instead of claiming an outcome.
did()  { if [[ $DRY_RUN -eq 1 ]]; then printf '   would: %s\n' "$*"; else printf '   ok: %s\n' "$*"; fi; }
have() { command -v "$1" >/dev/null 2>&1; }

TMPFILES=()
# One EXIT trap for every scratch file: a RETURN trap inside a helper runs after
# the helper's `local`s are gone, which is an unbound-variable error under set -u.
cleanup() { rm -f "${TMPFILES[@]}"; }
trap cleanup EXIT

usage() {
  cat <<'EOF'
usage: bash install.sh [options]

  --prefix DIR        install root for the checkouts, models and the switcher
                      (default: $HOME; models.yaml's paths are rewritten to it)
  --data-root DIR     model data root (default: /data)
  --bin-dir DIR       where to symlink the `switchboard` CLI (default: ~/.local/bin)
  --runtime-root DIR  switcher runtime state (default: ~/.switchboard)
  --python PATH       interpreter the switcher runs on (default: /usr/bin/python3)
  --only LIST         run only these sections (comma separated)
  --skip LIST         run every section except these
  --self-test         also run the model self-test: switches every model and
                      repopulates the q4e state dir (not run by default)
  --no-service        write the CLI and unit files but do not enable the unit
  --dry-run           print what each step would do, change nothing
  --allow-unverified-weights
                      accept a weight whose SHA-256 does not match the manifest
                      (read the notes for qwen27b in install-manifest.yaml first)

sections: prereq deps models dense engine profile switcher selftest
EOF
}

# ---------------------------------------------------------------- arguments
while [[ $# -gt 0 ]]; do
  case "$1" in
    --prefix) PREFIX="${2:?--prefix DIR}"; shift 2 ;;
    --data-root) DATA_ROOT="${2:?--data-root DIR}"; shift 2 ;;
    --bin-dir) BIN_DIR="${2:?--bin-dir DIR}"; shift 2 ;;
    --runtime-root) RUNTIME_ROOT="${2:?--runtime-root DIR}"; shift 2 ;;
    --python) PYTHON="${2:?--python PATH}"; shift 2 ;;
    --only) ONLY="${2:?--only LIST}"; shift 2 ;;
    --skip) SKIP="${2:?--skip LIST}"; shift 2 ;;
    --self-test) SELF_TEST=1; shift ;;
    --no-service) NO_SERVICE=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --allow-unverified-weights) ALLOW_UNVERIFIED_WEIGHTS=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (try --help)" ;;
  esac
done

for var in PREFIX DATA_ROOT BIN_DIR RUNTIME_ROOT; do
  eval "$var=\"\${$var/#\\~/\$HOME}\""
done
PREFIX="$(readlink -m "$PREFIX")"
DATA_ROOT="$(readlink -m "$DATA_ROOT")"
BIN_DIR="$(readlink -m "$BIN_DIR")"
RUNTIME_ROOT="$(readlink -m "$RUNTIME_ROOT")"
SCREAM="$PREFIX/Scream-P100"
LLAMA_FORK="$PREFIX/llama.cpp-kmic"
LLAMA_BUILD="$LLAMA_FORK/build-opt"
LLAMA_SERVER="$LLAMA_BUILD/bin/llama-server"
MODELS_DIR="$PREFIX/models"
GGUF="$MODELS_DIR/Qwen3.8-27B-UD-Q5_K_M.gguf"
Q4E_DATA="$DATA_ROOT/qwen4-35b-q4e"
FLASH_DATA="$DATA_ROOT/flash-next"
STATE_DIR="$RUNTIME_ROOT/state/q4e"
# The registry the app reads: models.yaml next to app.py unless the unit points
# SWITCHBOARD_CONFIG somewhere else (app.py's own default).
REGISTRY="$REPO_DIR/models.yaml"
INSTALLED_REGISTRY="$PREFIX/switchboard/models.yaml"

selected_sections() {
  local section list out=()
  if [[ -n "$ONLY" ]]; then list="${ONLY//,/ }"; else list="${SECTIONS_ALL[*]}"; fi
  if [[ -n "$SKIP" ]]; then
    for section in $list; do
      [[ ",${SKIP// /,}," == *",$section,"* ]] || out+=("$section")
    done
    list="${out[*]}"
  fi
  for section in $list; do
    case " ${SECTIONS_ALL[*]} selftest " in
      *" $section "*) ;;
      *) die "unknown section: $section (sections: ${SECTIONS_ALL[*]} selftest)" ;;
    esac
  done
  printf '%s\n' "$list"
}

SECTIONS_TO_RUN="$(selected_sections)"
[[ $SELF_TEST -eq 0 ]] || SECTIONS_TO_RUN="$SECTIONS_TO_RUN selftest"
selected() { [[ " $SECTIONS_TO_RUN " == *" $1 "* ]]; }

# ------------------------------------------------------- manifest (parse, pin)
# The manifest is the only source of pins. Rows come back tab-separated, one
# per line:   dep<TAB>name<TAB>url<TAB>sha
#             weight<TAB>model<TAB>url|path<TAB>sha256<TAB>note
# A weight row is emitted once its file entry is complete (the manifest puts
# url before sha256, and a note may follow), so the reader collects entries and
# flushes them at the end rather than emitting as it goes.
manifest_rows() {
  [[ -f "$MANIFEST" ]] || die "install manifest not found at $MANIFEST"
  "$PYTHON" - "$MANIFEST" <<'PY'
import sys

# A tiny reader for install-manifest.yaml. Not a YAML parser by design: the
# file's shape is fixed and checked here, so anything unexpected stops the run
# instead of being silently dropped.
section = None
current_model = None
rows = []
dep = None
entry = None


def flush_dep():
    global dep
    if dep is not None and dep.get("name"):
        rows.append(("dep", dep.get("name", ""), dep.get("url", ""), dep.get("sha", "")))
    dep = None


def flush_entry():
    global entry
    if entry is not None:
        target = entry.get("url") or entry.get("path")
        if not target:
            sys.exit("install-manifest.yaml: a weights entry has neither url nor path")
        rows.append(("weight", entry["model"], target,
                     entry.get("sha256", ""), entry.get("note", "")))
    entry = None


for raw in open(sys.argv[1]):
    line = raw.rstrip("\n")
    if not line.strip() or line.lstrip().startswith("#"):
        continue
    indent = len(line) - len(line.lstrip(" "))
    text = line.strip()
    if indent == 0:
        flush_dep()
        flush_entry()
        section = text.split(":", 1)[0]
        continue
    key, _, value = text.lstrip("- ").partition(":")
    key, value = key.strip(), value.strip()
    # The manifest quotes some scalars (a note, a "TODO: ..." hash); the quotes
    # are YAML, not data.
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]

    if section == "deps":
        if text.startswith("- "):
            flush_dep()
            dep = {}
        if dep is None:
            sys.exit("install-manifest.yaml: a dep key outside a dep entry: " + text)
        dep[key] = value
    elif section == "weights":
        if key == "model":
            flush_entry()
            current_model = value
        elif key in ("url", "path"):
            flush_entry()
            if current_model is None:
                sys.exit("install-manifest.yaml: a weights file before any model entry")
            entry = {"model": current_model, key: value}
        elif entry is not None and key in ("sha256", "note"):
            entry[key] = value
        elif key in ("sha256", "note"):
            sys.exit("install-manifest.yaml: %s outside a file entry: %s" % (key, text))

flush_dep()
flush_entry()
for row in rows:
    print("\t".join(str(field) for field in row))
PY
}

dep_row() {  # dep_row <name> -> "url<TAB>sha"
  manifest_rows | "$PYTHON" -c '
import sys
name = sys.argv[1]
for line in sys.stdin:
    f = line.rstrip("\n").split("\t")
    if f[0] == "dep" and f[1] == name:
        print(f[2] + "\t" + f[3]); break
' "$1"
}

weight_rows() { manifest_rows | grep -P '^weight\t' || true; }

need_pins() {
  local name
  for name in Scream-P100 llama.cpp-kmic; do
    [[ -n "$(dep_row "$name")" ]] || die "install-manifest.yaml has no pinned dep '$name'"
  done
}

# ------------------------------------------------------------------- helpers
clone_pinned() {  # clone_pinned <manifest name> <dir>
  local name="$1" dir="$2" row url sha
  row="$(dep_row "$name")"
  url="${row%%$'\t'*}"; sha="${row##*$'\t'}"
  [[ -n "$url" && -n "$sha" ]] || die "manifest: '$name' has no url/sha"

  if [[ -d "$dir/.git" ]]; then
    if [[ "$(git -C "$dir" rev-parse --short HEAD)" == "$(git -C "$dir" rev-parse --short "$sha" 2>/dev/null || echo none)" ]]; then
      ok "$name already at $sha ($dir)"
      return 0
    fi
    say "   $name: checking out $sha"
    run git -C "$dir" -c advice.detachedHead=false checkout -q "$sha"
    [[ $DRY_RUN -eq 1 ]] || [[ "$(git -C "$dir" rev-parse --short HEAD)" == "$(git -C "$dir" rev-parse --short "$sha")" ]] ||
      die "$name is not at the pinned $sha"
    did "$name checked out $sha ($dir)"
    return 0
  fi
  [[ -e "$dir" ]] && die "$dir exists and is not a git checkout — remove it or pick another --prefix"

  say "   cloning $name ($url) at $sha"
  # A pin is a commit, not a branch: clone the history (without blobs) and check
  # the commit out, which works for a short SHA and for a commit that is not the
  # tip of any branch.
  run git clone -q --filter=blob:none --no-checkout "$url" "$dir" ||
    run git clone -q --no-checkout "$url" "$dir"
  run git -C "$dir" -c advice.detachedHead=false checkout -q "$sha"
  if [[ $DRY_RUN -eq 0 ]]; then
    git -C "$dir" rev-parse --verify -q "$sha^{commit}" >/dev/null ||
      die "$name: $sha is not in $url (the pin is wrong or the clone is shallow)"
    [[ "$(git -C "$dir" rev-parse --short HEAD)" == "$(git -C "$dir" rev-parse --short "$sha")" ]] ||
      die "$name is not at the pinned $sha"
  fi
  did "$name at $sha ($dir)"
}

# Always succeeds: under `set -e` a helper that returns non-zero for "no such
# file" would end the run at its first absent file.
sha256_of() { if [[ -f "$1" ]]; then sha256sum "$1" | awk '{print $1}'; fi; }

weight_rows_for() {  # weight_rows_for <model> -> rows whose url/path is <model>...
  local model="$1"
  weight_rows | grep -P "\t$model\t" || true
}

fetch_pinned_file() {  # fetch_pinned_file <url> <dest> <sha256> <label> [note]
  local url="$1" dest="$2" want="$3" label="$4" note="${5:-}" got
  if [[ -z "$want" || "$want" == TODO* ]]; then
    warn "$label: install-manifest.yaml carries no usable SHA-256; downloading unverified"
    [[ -f "$dest" ]] && { ok "$label already present ($dest)"; return 0; }
    mkdir -p "$(dirname "$dest")"
    run curl -fL --retry 3 --retry-delay 5 -C - -o "$dest" "$url"
    return 0
  fi
  got="$(sha256_of "$dest")"
  if [[ "$got" == "$want" ]]; then
    ok "$label already present and verified ($dest)"
    return 0
  fi
  [[ -n "$got" ]] && warn "$label exists but does not match the manifest; re-fetching"
  mkdir -p "$(dirname "$dest")"
  say "   downloading $label -> $dest"
  run curl -fL --retry 3 --retry-delay 5 -C - -o "$dest" "$url"
  [[ $DRY_RUN -eq 1 ]] && return 0
  got="$(sha256_of "$dest")"
  if [[ "$got" != "$want" ]]; then
    if [[ $ALLOW_UNVERIFIED_WEIGHTS -eq 1 ]]; then
      warn "$label: SHA-256 mismatch (want $want, got $got), accepted because"
      warn "--allow-unverified-weights was given. manifest note: ${note:-none}"
      return 0
    fi
    die "$label does not hash to its pin:
       want $want
       got  $got
       file $dest
     The manifest note next to this entry says why the box copy can differ:
       ${note:-none}
     Do not pass --allow-unverified-weights until you have read that note."
  fi
  ok "$label verified against the manifest"
}

verify_aux_file() {  # verify_aux_file <path> <sha256> <label> [note]
  local path="$1" want="$2" label="$3" note="${4:-}" got
  if [[ -z "$want" || "$want" == TODO* ]]; then
    todo "$label: no SHA-256 in the manifest to check ($path)"
    return 0
  fi
  if [[ ! -e "$path" ]]; then
    warn "$label missing at $path${note:+ (manifest: $note)}"
    return 0
  fi
  got="$(sha256_of "$path")"
  if [[ "$got" == "$want" ]]; then
    ok "$label matches the manifest ($path)"
  else
    die "$label at $path does not match the manifest:
       want $want
       got  $got
     ${note:-}"
  fi
}

cuda_env_for_engines() {
  # toolchain.sh (build.sh, engine-q4e/build.sh) refuses a host compiler newer
  # than the toolkit accepts, and that ceiling moves with the CUDA version:
  # 12.0-12.3 take gcc 12 at most, 12.4+ take 13. So pick by toolkit version
  # rather than always preferring the newest g++ (build.sh --32g on CUDA 12.0
  # otherwise dies with "g++-13 is gcc 13, CUDA 12.0 takes gcc 12 at most").
  local toolkit ver major minor hostcxx
  local -a roots
  read -r -a roots <<< "${CUDA_ROOTS:-/usr/local}"   # overridable so a test can pin the toolkit
  toolkit="$(find "${roots[@]}" -maxdepth 1 -type d -name 'cuda-12.*' -printf '%p\n' 2>/dev/null | sort -V | tail -1 || true)"
  if [[ -n "$toolkit" ]]; then
    export CUDA="$toolkit"
    ok "engine builds use CUDA=$CUDA"
  else
    warn "no /usr/local/cuda-12.*: engine builds will use nvcc from PATH, which may refuse g++-13"
  fi
  ver="${toolkit##*/cuda-}"; major="${ver%%.*}"; minor="${ver#*.}"; minor="${minor%%.*}"
  if [[ "$major" == 12 && "$minor" != "" && "$minor" -lt 4 ]]; then hostcxx="g++-12"; else hostcxx="g++-13"; fi
  if have "$hostcxx"; then
    export HOSTCXX="${HOSTCXX:-$hostcxx}"
    ok "engine builds use HOSTCXX=$HOSTCXX"
  elif have g++-13; then
    warn "only g++-13 is installed and CUDA ${ver:-?} refuses it (12.4+ takes 13): install g++-12"
  fi
}

install_unit_file() {  # install_unit_file <repo-relative unit> <unit name> [env lines...]
  local rel="$1" name="$2"; shift 2
  local src="$REPO_DIR/$rel"
  [[ -f "$src" ]] || die "unit file missing: $src"
  local dest="$HOME/.config/systemd/user/$name" rendered kv
  rendered="$(mktemp)"; TMPFILES+=("$rendered")
  # The checkout path is this install's, not the unit's default, and the
  # switcher's unit must run this box's interpreter. ExecStart is only rewritten
  # where it runs app.py — the llama-server unit keeps its command line verbatim.
  sed -e "s|^WorkingDirectory=.*|WorkingDirectory=$REPO_DIR|" "$src" > "$rendered"
  if grep -q '^ExecStart=.*app\.py' "$rendered"; then
    sed -i "s|^ExecStart=.*|ExecStart=$PYTHON app.py|" "$rendered"
  fi
  [[ "$PREFIX" == "$HOME" ]] || sed -i "s|%h|$PREFIX|g" "$rendered"
  for kv in "$@"; do
    sed -i "/^\[Service\]$/a $kv" "$rendered"
  done
  if [[ $DRY_RUN -eq 1 ]]; then
    say "   would install $dest with:"
    sed 's/^/     /' "$rendered"
    return 0
  fi
  mkdir -p "$(dirname "$dest")"
  if [[ -f "$dest" ]] && cmp -s "$rendered" "$dest"; then
    ok "$name already installed unchanged ($dest)"
  else
    cp "$rendered" "$dest"
    ok "installed $dest"
  fi
}

# ------------------------------------------------------------------ 1. prereq
sec_prereq() {
  step "1/8 prereq"
  local problems=() gpus="" gpus_ok=0 ram_gb distro cuda_ver driver missing=() mem_kb pkg
  local mem line

  if have nvidia-smi; then
    gpus="$(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits 2>/dev/null || true)"
    [[ -n "$gpus" ]] || problems+=("nvidia-smi returned no GPU (driver loaded?)")
    while IFS= read -r line; do
      [[ -n "$line" ]] || continue
      mem="${line##*, }"
      [[ "$mem" =~ ^[0-9]+$ ]] && (( mem >= 16000 )) && gpus_ok=$((gpus_ok + 1))
    done <<< "$gpus"
    (( gpus_ok >= 2 )) || problems+=("2 GPUs with >=16000 MiB are needed; nvidia-smi reports: ${gpus:-none}")
    driver="$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -1 || true)"
    if [[ -n "$driver" ]] && [[ ! "$driver" == 580.* ]]; then
      problems+=("driver 580.x is needed; found $driver")
    fi
  else
    problems+=("nvidia-smi not found (install the NVIDIA driver 580)")
  fi

  mem_kb="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)"
  ram_gb=$(( mem_kb / 1024 / 1024 ))
  (( ram_gb >= 58 )) || problems+=(">=58 GB of RAM is needed; found ${ram_gb} GB")

  distro="$(lsb_release -ds 2>/dev/null || true)"
  [[ "$distro" == Ubuntu\ 24.04* ]] || problems+=("Ubuntu 24.04 is needed; found ${distro:-unknown}")

  if have nvcc; then
    cuda_ver="$(nvcc --version | sed -n 's/.*release \([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p')"
    [[ "$cuda_ver" =~ ^12\. ]] || problems+=("a CUDA 12.x toolkit is needed; nvcc reports ${cuda_ver:-unknown}")
  else
    problems+=("nvcc not found (install a CUDA 12.x toolkit)")
  fi

  for pkg in git make g++ g++-13; do
    have "$pkg" || missing+=("$pkg")
  done
  (( ${#missing[@]} == 0 )) || problems+=("missing commands: ${missing[*]} (apt install git build-essential g++-13)")

  if (( ${#problems[@]} > 0 )); then
    printf 'install: prerequisites are not met:\n' >&2
    for pkg in "${problems[@]}"; do printf '  - %s\n' "$pkg" >&2; done
    exit 1
  fi

  ok "2x GPU: ${gpus//$'\n'/, }"
  ok "RAM: ${ram_gb} GB"
  ok "OS: $distro"
  ok "CUDA toolkit on PATH: $cuda_ver ($(command -v nvcc))"
  ok "driver: $driver"
  ok "git, build-essential and g++-13 present"
  have numactl || warn "numactl not installed: run.sh warns and the engine keeps host memory on one NUMA node"
  if [[ -d /usr/local/cuda-12.4 ]]; then
    ok "CUDA 12.4 present at /usr/local/cuda-12.4 (what the engine builds use)"
  else
    warn "no /usr/local/cuda-12.4 (12.0-12.3 take gcc 12 at most, so the engines would be built with g++-13 refused)"
  fi
}

# -------------------------------------------------------------------- 2. deps
sec_deps() {
  step "2/8 deps (pinned from install-manifest.yaml)"
  need_pins
  run mkdir -p "$PREFIX"
  clone_pinned Scream-P100 "$SCREAM"
  clone_pinned llama.cpp-kmic "$LLAMA_FORK"
  local pinned
  pinned="$(dep_row Strata)"; pinned="${pinned##*$'\t'}"
  [[ -n "$pinned" ]] || die "install-manifest.yaml has no pinned dep 'Strata'"
  ok "Strata ($pinned) is installed by setup.sh into <data>/strata-v0.2.9, which"
  ok "run.sh and the profiles use; the profile step verifies it against this pin"
}

# ------------------------------------------------------------------ 3. models
# The two upstream invocations live in one place so the dry run's plan and the
# real commands cannot drift apart: qwen4_35b selects the q4e engine by default
# (setup.sh's own case statement), q4_k_xl is the split engine, and this class of
# box has 58 GiB, which is setup.sh's RAM=64 case — its own help documents that
# for a 64 GB machine, and it is why the profile names build-32g below.
models_specs() {
  printf '%s\n' "qwen4_35b|$Q4E_DATA|" "q4_k_xl|$FLASH_DATA|--ram 64"
}

models_argv() {  # models_argv <model|data|extra> -> MODELS_ARGV
  local spec="$1" model data extra extra_words
  model="${spec%%|*}"; spec="${spec#*|}"
  data="${spec%%|*}"; extra="${spec#*|}"
  MODELS_ARGV=(bash setup.sh "$data" --model "$model")
  if [[ -n "$extra" ]]; then
    read -r -a extra_words <<< "$extra"
    MODELS_ARGV+=("${extra_words[@]}")
  fi
}

sec_models() {
  step "3/8 models (setup.sh: q4e + flash-next)"
  local spec data
  local -a engines_cmd=(bash build.sh --32g)
  # FU-2: the engine writes its save/restore lines to its own log file; this patch puts them on the server's
  # stdout, which is the log the switcher tees. Strata is Python, so there is nothing to rebuild.
  local -a strata_patch=(bash "$REPO_DIR/scripts/patch-strata-stderr.sh" "$Q4E_DATA/strata-v0.2.9")
  # build.sh --32g runs engine-32g/'s four patch scripts over its copy of engine/; two of their patterns
  # are older than the engine's refill-loop/arena_set refactor, so the build dies at section 3 without
  # this (wi-psb-07). Before the build, on the checkout that build reads.
  local -a ssd_patch=(bash "$REPO_DIR/scripts/patch-engine-32g-ssd.sh" "$SCREAM")

  if [[ $DRY_RUN -eq 1 ]]; then
    say "   would run: ${ssd_patch[*]}"
    say "   would run: (cd $SCREAM && ${engines_cmd[*]})"
    while IFS= read -r spec; do
      models_argv "$spec"
      say "   would run: (cd $SCREAM && ${MODELS_ARGV[*]})"
    done < <(models_specs)
    say "   would run: ${strata_patch[*]}"
    return 0
  fi
  [[ -f "$SCREAM/setup.sh" ]] || die "no $SCREAM/setup.sh — run the deps section first"

  cuda_env_for_engines
  say "   ${ssd_patch[*]}"
  "${ssd_patch[@]}"

  # setup.sh builds no engines itself ("everything the engine needs besides
  # itself — run build.sh first"), and flash-next's 64 GB profile runs
  # build-32g/split/strata-split-2.
  if [[ -x "$SCREAM/build-32g/split/strata-split-2" ]]; then
    ok "low-RAM split engine already built (build-32g/split/strata-split-2)"
  else
    say "   building the low-RAM split engine (${engines_cmd[*]})"
    ( cd "$SCREAM" && "${engines_cmd[@]}" )
  fi

  while IFS= read -r spec; do
    models_argv "$spec"
    data="${spec#*|}"; data="${data%%|*}"
    if [[ -f "$data/profile.json" ]]; then
      ok "$data/profile.json already present"
      continue
    fi
    say "   ${MODELS_ARGV[*]} (downloads and verifies the weights)"
    ( cd "$SCREAM" && "${MODELS_ARGV[@]}" )
    [[ -f "$data/profile.json" ]] || die "setup.sh did not write $data/profile.json"
  done < <(models_specs)

  verify_strata
  say "   ${strata_patch[*]}"
  "${strata_patch[@]}"
  verify_aux_files
}

verify_strata() {
  local pinned row head dir data
  row="$(dep_row Strata)"; pinned="${row##*$'\t'}"
  for data in "$Q4E_DATA" "$FLASH_DATA"; do
    dir="$data/strata-v0.2.9"
    if [[ ! -d "$dir/.git" ]]; then
      warn "no Strata checkout at $dir (is $data/profile.json missing?)"
      continue
    fi
    head="$(git -C "$dir" rev-parse HEAD)"
    if [[ "$head" == "$(git -C "$dir" rev-parse "$pinned" 2>/dev/null || echo none)" ]]; then
      ok "Strata at $dir is the manifest pin ($pinned)"
    else
      die "Strata at $dir is $head, not the manifest's $pinned"
    fi
  done
}

verify_aux_files() {
  # The manifest's `path:` entries are files the box has on disk (the extracted
  # tokenizer, the grafted MTP shard, the pinned checkout's draft vocab). They
  # are not downloaded; they are checked here — where the manifest is the only
  # consumer — so a box that made them differently cannot pass unnoticed. A path
  # under /data follows --data-root; anything missing is a warning, not a stop,
  # because some of them are produced by the dense section's downloads.
  local model path want note
  while IFS=$'\t' read -r _ model path want note; do
    [[ "$path" == /* ]] || continue
    if [[ "$path" == /data/* ]]; then path="$DATA_ROOT${path#/data}"; fi
    verify_aux_file "$path" "$want" "$model: $(basename "$path")" "$note"
  done < <(weight_rows)
}

# ------------------------------------------------------------------- 4. dense
sec_dense() {
  step "4/8 dense model (qwen27b: llama.cpp-kmic + the 27B GGUF)"
  if [[ $DRY_RUN -eq 0 ]]; then
    [[ -d "$LLAMA_FORK" ]] || die "no $LLAMA_FORK — run the deps section first"
    have nvcc || die "nvcc is not on PATH: llama-server is a CUDA build (see the prereq section)"
  fi

  if [[ -x "$LLAMA_SERVER" ]]; then
    ok "llama-server already built ($LLAMA_SERVER)"
  else
    # Mirror the box's build-opt/CMakeCache.txt: Release, sm_60, CUDA with flash
    # attention, g++-12 as the host compiler (nvcc 12.0 refuses gcc 13).
    local cxx cuda_ver
    cxx="$(command -v g++-12 || command -v g++ || true)"
    cuda_ver="$({ nvcc --version 2>/dev/null || true; } | sed -n 's/.*release \([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p')"
    say "   configuring $LLAMA_BUILD (nvcc ${cuda_ver:-unknown} from PATH, host compiler $cxx)"
    run cmake -S "$LLAMA_FORK" -B "$LLAMA_BUILD" \
      -DCMAKE_BUILD_TYPE=Release \
      -DCMAKE_CUDA_ARCHITECTURES=60 \
      -DGGML_CUDA=ON \
      -DGGML_CUDA_FA=ON \
      -DGGML_CUDA_GRAPHS=ON \
      -DGGML_CUDA_FA_QUANTS=all \
      -DGGML_CUDA_COMPRESSION_MODE=size \
      -DGGML_NATIVE=ON \
      -DLLAMA_BUILD_SERVER=ON \
      -DLLAMA_USE_PREBUILT_UI=OFF \
      -DLLAMA_BUILD_UI=OFF \
      -DCMAKE_CXX_COMPILER="$cxx"
    # One nvcc job at a time is already heavy; never more jobs than cores.
    run cmake --build "$LLAMA_BUILD" --target llama-server -j "$(nproc)"
    [[ $DRY_RUN -eq 1 ]] || [[ -x "$LLAMA_SERVER" ]] || die "the build did not produce $LLAMA_SERVER"
    did "built $LLAMA_SERVER"
  fi

  local row url sha note
  row="$(weight_rows_for qwen27b)"; row="${row%%$'\n'*}"   # no pipe to head: SIGPIPE would trip pipefail
  [[ -n "$row" ]] || die "install-manifest.yaml has no qwen27b weight entry"
  url="$(printf '%s' "$row" | cut -f3)"
  sha="$(printf '%s' "$row" | cut -f4)"
  note="$(printf '%s' "$row" | cut -f5)"
  fetch_pinned_file "$url" "$GGUF" "$sha" "qwen27b GGUF" "$note"

  install_unit_file "systemd/llama-server.service" "llama-server.service"
  if [[ $DRY_RUN -eq 0 && $NO_SERVICE -eq 0 ]]; then
    systemctl --user daemon-reload
    # Enable for boot, but do NOT start it now: the switcher starts models on
    # demand, and a pre-started llama-server holds VRAM that trips the switcher's
    # VRAM-idle wait (and the self-test's first switch).
    systemctl --user enable llama-server || die "could not enable llama-server.service"
    ok "llama-server.service enabled for boot (:1234; the switcher starts it)"
  elif [[ $NO_SERVICE -eq 1 ]]; then
    todo "unit written but not enabled (--no-service)"
  fi
}

# ------------------------------------------------------------------ 5. engine
sec_engine() {
  step "5/8 engine patch + rebuild (q4e KV persistence)"
  local patch="$REPO_DIR/scripts/patch-q4e-kv-persistence.sh"
  [[ -f "$patch" ]] || die "scripts/patch-q4e-kv-persistence.sh is missing"
  cuda_env_for_engines
  if [[ $DRY_RUN -eq 1 ]]; then
    say "   would run: SCREAM_P100=$SCREAM bash $patch --build"
    return 0
  fi
  [[ -d "$SCREAM/engine-q4e/src" ]] || die "no $SCREAM/engine-q4e — run the deps section first"
  SCREAM_P100="$SCREAM" bash "$patch" --build
  [[ -x "$SCREAM/engine-q4e/build/q4e" ]] || die "the engine did not build: $SCREAM/engine-q4e/build/q4e"
  ok "engine built: $SCREAM/engine-q4e/build/q4e"
}

# ----------------------------------------------------------------- 6. profile
sec_profile() {
  step "6/8 profile (exe + Q4E_STATE_DIR into profile.json)"
  local data="${1:-$Q4E_DATA}"
  local profile="$data/profile.json"
  local gen="$REPO_DIR/scripts/gen-profile.py" exe="$SCREAM/engine-q4e/build/q4e"
  [[ -f "$gen" ]] || die "scripts/gen-profile.py is missing"
  if [[ $DRY_RUN -eq 1 ]]; then
    say "   would run: $PYTHON $gen --profile $profile --exe $exe --state-dir $STATE_DIR"
    return 0
  fi
  [[ -f "$profile" ]] || die "no $profile — run the models section first (setup.sh writes it)"
  [[ -x "$exe" ]] || warn "profile.json will name an engine that is not built yet: $exe"
  "$PYTHON" "$gen" --profile "$profile" --exe "$exe" --state-dir "$STATE_DIR"
  if ! "$PYTHON" - "$profile" "$exe" "$STATE_DIR" <<'PY'
import json, sys

profile = json.load(open(sys.argv[1]))
assert profile.get("exe") == sys.argv[2], profile.get("exe")
assert profile["env"]["Q4E_STATE_DIR"] == sys.argv[3], profile["env"].get("Q4E_STATE_DIR")
print("   ok: profile.json exe=%s" % profile["exe"])
print("   ok: profile.json env.Q4E_STATE_DIR=%s" % profile["env"]["Q4E_STATE_DIR"])
PY
  then
    die "profile.json did not take the generator's values"
  fi
}

# ---------------------------------------------------------------- 7. switcher
sec_switcher() {
  step "7/8 switcher (requirements, models.yaml, CLI, unit)"
  local need_config=""
  [[ -f "$REPO_DIR/requirements.txt" ]] || die "requirements.txt is missing"

  if [[ $DRY_RUN -eq 0 ]]; then
    if [[ "$PYTHON" != /* ]]; then PYTHON="$(command -v "$PYTHON" || true)"; fi
    [[ -n "$PYTHON" && -x "$PYTHON" ]] || die "--python $PYTHON is not an executable"
  fi

  # The unit runs $PYTHON app.py, so the requirements must be importable by that
  # interpreter. Already importable is the idempotent path (and the one the
  # reference box is on).
  if [[ $DRY_RUN -eq 1 ]]; then
    say "   would check: $PYTHON -c 'import flask, yaml'"
    say "   would run:   $PYTHON -m pip install --user -r $REPO_DIR/requirements.txt (only if missing)"
  elif "$PYTHON" -c 'import flask, yaml' 2>/dev/null; then
    ok "flask + PyYAML already importable by $PYTHON"
  elif "$PYTHON" -m pip install --user -r "$REPO_DIR/requirements.txt"; then
    ok "installed requirements.txt for $PYTHON"
  else
    warn "$PYTHON is externally managed (PEP 668) and refused the install; retrying"
    warn "with --break-system-packages: the systemd unit runs this very"
    warn "interpreter, so a venv would not be on the unit's import path"
    "$PYTHON" -m pip install --user --break-system-packages -r "$REPO_DIR/requirements.txt" ||
      die "could not install requirements.txt for $PYTHON"
    ok "installed requirements.txt for $PYTHON (--break-system-packages)"
  fi

  # models.yaml: the shipped registry with its paths pointed at this install.
  if [[ $DRY_RUN -eq 1 ]]; then
    say "   would write $INSTALLED_REGISTRY from $REPO_DIR/models.yaml"
    say "     paths.scream_p100 -> $SCREAM, paths.data_root -> $DATA_ROOT"
  else
    mkdir -p "$(dirname "$INSTALLED_REGISTRY")"
    if ! "$PYTHON" - "$REPO_DIR/models.yaml" "$INSTALLED_REGISTRY" "$SCREAM" "$DATA_ROOT" <<'PY'
import re, sys

src, dest, scream, data_root = sys.argv[1:5]
out, in_paths = [], False
for line in open(src):
    if re.match(r"^paths:\s*$", line):
        in_paths = True
        out.append(line)
        continue
    if in_paths and line.strip() and not line.startswith(" "):
        in_paths = False
    if in_paths and line.lstrip().startswith("scream_p100:"):
        line = '  scream_p100: "%s"\n' % scream
    elif in_paths and line.lstrip().startswith("data_root:"):
        line = '  data_root: "%s"\n' % data_root
    out.append(line)
open(dest, "w").write("".join(out))
PY
    then
      die "could not write $INSTALLED_REGISTRY"
    fi
    ok "wrote $INSTALLED_REGISTRY (paths for prefix=$PREFIX data-root=$DATA_ROOT)"
  fi

  # app.py reads models.yaml next to itself unless SWITCHBOARD_CONFIG says
  # otherwise; only a non-default prefix needs the unit to say so.
  if [[ "$INSTALLED_REGISTRY" == "$REGISTRY" ]]; then
    ok "this checkout's own models.yaml is the registry app.py reads"
  else
    need_config=1
    warn "the unit gets Environment=SWITCHBOARD_CONFIG=$INSTALLED_REGISTRY"
    warn "export the same variable to drive the CLI by hand on this box"
  fi

  if [[ $NO_SERVICE -eq 1 ]]; then
    todo "not installing the CLI symlink or the unit (--no-service)"
    return 0
  fi

  run mkdir -p "$BIN_DIR"
  if [[ -e "$BIN_DIR/switchboard" ]]; then
    ok "$BIN_DIR/switchboard already exists"
  else
    run ln -s "$REPO_DIR/switchboard" "$BIN_DIR/switchboard"
    did "linked $BIN_DIR/switchboard -> $REPO_DIR/switchboard"
  fi
  case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) warn "$BIN_DIR is not on your PATH; call $REPO_DIR/switchboard directly" ;;
  esac

  # install-service.sh is the unit's only renderer (WorkingDirectory, the
  # interpreter, and SWITCHBOARD_CONFIG when the registry lives elsewhere).
  if [[ $DRY_RUN -eq 1 ]]; then
    say "   would run: PYTHON=$PYTHON${need_config:+ SWITCHBOARD_CONFIG=$INSTALLED_REGISTRY} bash $REPO_DIR/scripts/install-service.sh"
    return 0
  fi
  PYTHON="$PYTHON" SWITCHBOARD_CONFIG="${need_config:+$INSTALLED_REGISTRY}" \
    bash "$REPO_DIR/scripts/install-service.sh" || die "scripts/install-service.sh failed"
  ok "switchboard.service enabled and serving :9000"
}

# --------------------------------------------------------------- 8. selftest
sec_selftest() {
  step "8/8 self-test (opt-in: loads every model once)"
  local cli="$REPO_DIR/switchboard" ids id
  [[ $DRY_RUN -eq 0 ]] || { say "   would switch every model in turn, check /health, then one q4e chat and its save"; return 0; }
  [[ -f "$REGISTRY" ]] || die "no $REGISTRY — run the switcher section first"

  ids="$(registry_query 'print(" ".join(yaml.safe_load(open(sys.argv[1]))["models"]))')" ||
    die "could not read the model ids from $REGISTRY"
  [[ -n "$ids" ]] || die "$REGISTRY defines no models"

  # Fresh-install rigor: the save this test looks for must be written by this
  # run, not left over from an earlier one.
  if [[ -e "$STATE_DIR" ]]; then
    say "   resetting the q4e state dir $STATE_DIR (fresh-install rigor)"
    rm -rf "$STATE_DIR"
  fi

  for id in $ids; do
    say "   switching to $id (this loads the model: minutes)"
    switchboard "$cli" switch "$id" || die "switchboard switch $id failed ($?)"
    switchboard "$cli" status | grep -q 'health: healthy' || {
      switchboard "$cli" status || true
      die "$id did not report healthy"
    }
    ok "$id healthy"
    [[ "$id" == q4e ]] && one_chat_then_save
  done
  ok "every model answered its health check"
}

registry_query() {  # registry_query <python body, argv[1] = registry>
  SWITCHBOARD_CONFIG="$REGISTRY" "$PYTHON" -c "import sys, yaml
$1" "$REGISTRY"
}

switchboard() { SWITCHBOARD_CONFIG="$REGISTRY" "$@"; }

one_chat_then_save() {
  local port next manifest
  port="$(registry_query 'print(yaml.safe_load(open(sys.argv[1]))["models"]["q4e"]["port"])')" ||
    die "could not read the q4e port from $REGISTRY"
  say "   one chat on :$port, then switch away (the save happens on the way out)"
  curl -fsS -m 600 "http://127.0.0.1:$port/v1/chat/completions" \
    -H 'Content-Type: application/json' \
    -d '{"model":"q4e","messages":[{"role":"user","content":"Reply with the single word: ready"}],"max_tokens":4}' \
    >/dev/null || die "the q4e server did not answer a chat request on :$port"
  ok "chat answered"

  next="$(registry_query 'print(next(m for m in yaml.safe_load(open(sys.argv[1]))["models"] if m != "q4e"))')" ||
    die "no second model in $REGISTRY to switch away to"
  switchboard "$REPO_DIR/switchboard" switch "$next" ||
    die "could not switch away from q4e"

  # The engine writes <state dir>/state/index plus state/conv-<n>/manifest whose
  # first line is `format=q4e-conv-2` — the state version this test is named for.
  manifest="$(grep -l '^format=q4e-conv-2$' "$STATE_DIR"/state/conv-*/manifest 2>/dev/null | head -1 || true)"
  if [[ -z "$manifest" ]]; then
    die "no q4e-conv-2 save under $STATE_DIR after switching away (see $RUNTIME_ROOT/q4e.log)"
  fi
  grep -qE '^positions=[1-9]' "$manifest" ||
    die "the save at $manifest holds no positions (see $RUNTIME_ROOT/q4e.log)"
  ok "q4e-conv-2 save landed: $manifest ($(grep -m1 '^positions=' "$manifest"))"
}

# ---------------------------------------------------------------------- main
step "P100 switchboard install (prefix=$PREFIX data-root=$DATA_ROOT registry=$REGISTRY)"
say "sections: $SECTIONS_TO_RUN${SKIP:+ (skipping: $SKIP)}"
[[ $DRY_RUN -eq 0 ]] || say "dry run: nothing will be changed"

selected prereq && sec_prereq
selected deps && sec_deps
selected models && sec_models
selected dense && sec_dense
selected engine && sec_engine
selected profile && sec_profile
selected switcher && sec_switcher
if selected selftest; then
  sec_selftest
elif [[ $SELF_TEST -eq 0 ]]; then
  say ""
  say "next: the self-test loads every model once (minutes each):"
  say "  bash $REPO_DIR/install.sh --only selftest --prefix $PREFIX --data-root $DATA_ROOT"
fi
step "install complete"
