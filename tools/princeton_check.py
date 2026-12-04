"""Score received bursts against a Princeton (PT2262) frame: 24 bits + sync."""
import json, sys
bursts = json.load(open(sys.argv[1]))
good = 0
for b in bursts:
    p = b["pulses"]
    if len(p) < 48:
        print("short", len(p), b["rssi"]); continue
    pairs = [(p[i], p[i + 1]) for i in range(0, 48, 2)]
    te = sorted(min(a, c) for a, c in pairs)[12]
    bits, ok = "", True
    for m, s in pairs:
        if abs(m - te) < te * .5 and abs(s - 3 * te) < te * 1.2: bits += "0"
        elif abs(m - 3 * te) < te * 1.2 and abs(s - te) < te * .5: bits += "1"
        else: bits += "?"; ok = False
    good += ok
    print("OK " if ok else "BAD", len(p), b["rssi"], "te", te, hex(int(bits, 2)) if ok else bits)
print("decoded", good, "of", len(bursts))

# Protocol-independent check: do repeats of the same frame match each other?
from collections import Counter
by_len = Counter(len(b["pulses"]) for b in bursts)
n, cnt = by_len.most_common(1)[0] if by_len else (0, 0)
same = [b["pulses"] for b in bursts if len(b["pulses"]) == n]
if len(same) >= 2:
    ref = same[0]
    errs = [max(abs(a - c) for a, c in zip(ref[:-1], s[:-1])) for s in same[1:]]
    print(f"repeat check: {cnt} bursts with {n} levels; max level difference vs first: {errs}")
    print("levels of first:", ref)
