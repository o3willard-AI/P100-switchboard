# Backlog — upstream donations (deferred for pressure testing)

**Status:** deferred. Standing rule: backlog these contributions for at least a
few weeks, pressure test our own P100 setup, and build a few projects with the
local P100s before opening any PR upstream. Revisit once the switchboard has
carried 2–3 real projects in production use.

Four candidates. Three are ready to submit as-is; one needs a small build first.

| Upstream | Patch (in-tree) | State |
|---|---|---|
| `Megla123/Scream-P100` | `patches/q4e-kv-persistence.patch` | ready — generic engine save/restore, GPU-tested, against `bdb2f60` |
| `Megla123/Scream-P100` | `patches/engine-32g-ssd.patch` | ready — fixes the stale `--32g` anchor upstream's refactor broke |
| `Niko1221/Strata` | `patches/strata-engine-stderr.patch` | ready — engine save/restore lines surfaced to the server stdout, against `c62d5e3` |
| `Niko1221/Strata` | FU-1: `profile.json` env inherit-and-override | needs work — only the interim (`gen-profile.py`) shipped; the upstream fix is unbuilt |

The q4e persistence candidate is detailed in
`docs/backlog/kv-persistence-upstream-donation.md`.

Donation discipline:

- strip everything deployment-specific (IPs, `/data/...` paths, creds) — the
  three ready patches are already generic (no IPs, paths, or creds);
- frame each as the generic feature or fix it is, not as "how we switch models";
- validate locally first (the switchboard is proven end-to-end on a fresh
  install), then offer as a PR;
- submit only after the confidence gate: a few weeks of real use plus a few
  built projects.
