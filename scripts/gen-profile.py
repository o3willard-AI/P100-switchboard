#!/usr/bin/env python3
"""Ensure the engine's profile.json carries the two things the install path
must inject, leaving everything else untouched:

  - `exe` set to the given engine binary path
  - `env.Q4E_STATE_DIR` set to the given persistence directory

Strata's engine spawn builds the engine's environment from
`profile.json["env"]` (a whitelist) and drops the parent process env, so
the persistence directory must live in profile.json — this script is the
single owner of that contract.

Idempotent: running it twice produces the same file.
Stdlib only.
"""

import argparse
import json
import sys

# q4e engine constants, defaulted when absent from the profile's env
# (matches the reference profile.json on infer-p100).
DEFAULT_ENV = {
    "Q4E_SLOT_CTX": "8192",
    "Q4E_KV_KEEP_TIER_MIB": "1500",
    "Q4E_KV_MIN_CACHE": "20480",
}


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Write exe + env.Q4E_STATE_DIR into an engine profile.json."
    )
    ap.add_argument("--profile", required=True, help="path to the engine profile.json")
    ap.add_argument("--exe", required=True, help="path to the engine binary")
    ap.add_argument("--state-dir", required=True, help="persistence directory (Q4E_STATE_DIR)")
    args = ap.parse_args()

    try:
        with open(args.profile) as f:
            profile = json.load(f)
    except FileNotFoundError:
        print(
            f"gen-profile: profile not found: {args.profile} "
            "(setup.sh should have created it first)",
            file=sys.stderr,
        )
        return 1
    except json.JSONDecodeError as e:
        print(f"gen-profile: {args.profile} is not valid JSON: {e}", file=sys.stderr)
        return 1

    if not isinstance(profile, dict):
        print(f"gen-profile: {args.profile} must contain a JSON object", file=sys.stderr)
        return 1

    profile["exe"] = args.exe
    env = profile.get("env")
    if env is None:
        env = {}
    elif not isinstance(env, dict):
        print(f"gen-profile: {args.profile}: 'env' must be an object", file=sys.stderr)
        return 1
    for key, default in DEFAULT_ENV.items():
        env.setdefault(key, default)
    env["Q4E_STATE_DIR"] = args.state_dir
    profile["env"] = env

    with open(args.profile, "w") as f:
        json.dump(profile, f, indent=2)
        f.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
