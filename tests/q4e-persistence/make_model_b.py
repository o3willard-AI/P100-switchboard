#!/usr/bin/env python3
"""make_model_b.py SRC_SHARD1 OUT_DIR: "model B" for the fingerprint test: shard 1 copied with one weight changed (a value of
output_norm.weight, or the first F32 tensor in the shard, nudged), shard 2 linked. Same architecture, different weights."""
import os, shutil, struct, sys
src, out = sys.argv[1], sys.argv[2]
os.makedirs(out, exist_ok=True)

def rd(f, fmt):
    return struct.unpack("<" + fmt, f.read(struct.calcsize("<" + fmt)))

def rstr(f):
    (n,) = rd(f, "Q"); return f.read(n).decode("utf-8", "replace")

SIZES = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
def skip_val(f, t):
    if t == 8: rstr(f)
    elif t == 9:
        (et, n) = rd(f, "IQ")
        for _ in range(n): skip_val(f, et)
    else: f.read(SIZES[t])

with open(src, "rb") as f:
    assert f.read(4) == b"GGUF"
    (ver, nt, nkv) = rd(f, "IQQ")
    align = 32
    for _ in range(nkv):
        k = rstr(f); (t,) = rd(f, "I")
        if k == "general.alignment" and t == 4: (align,) = rd(f, "I")
        else: skip_val(f, t)
    tensors = []
    for _ in range(nt):
        name = rstr(f); (nd,) = rd(f, "I"); dims = rd(f, "Q" * nd); (tt, off) = rd(f, "IQ")
        tensors.append((name, tt, off))
    data0 = (f.tell() + align - 1) // align * align
pick = next((t for t in tensors if t[0] == "output_norm.weight"), None) or next(t for t in tensors if t[1] == 0)
name, tt, off = pick
assert tt == 0, "an F32 tensor"
pos = data0 + off
base = os.path.basename(src)
dst = os.path.join(out, base)
print(f"copying {src} ({os.path.getsize(src) / 1e9:.1f} GB) ...", flush=True)
shutil.copyfile(src, dst)
with open(dst, "r+b") as g:
    g.seek(pos); (v,) = struct.unpack("<f", g.read(4))
    nv = v * 1.01 + 1e-3
    g.seek(pos); g.write(struct.pack("<f", nv))
print(f"changed {name}[0] at byte {pos}: {v!r} -> {nv!r}")
s2 = src.replace("-00001-of-", "-00002-of-")
if s2 != src and os.path.exists(s2):
    l = os.path.join(out, os.path.basename(s2))
    if not os.path.exists(l): os.symlink(s2, l)
    print("linked", l)
