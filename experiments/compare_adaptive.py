"""Quick comparison: adaptive vs baselines. python experiments/compare_adaptive.py [seeds]"""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import metrics as M, netmodel as N, sim as S, tokentrace as T
seeds = int(sys.argv[1]) if len(sys.argv) > 1 else 30
trs = [t for t in T.load_dir(ROOT / "traces_synthetic") if t.length_class == "medium"]
P = ["tcp", "eloquent", "fixed4", "adaptive"]
print(f"{'condition':36s}" + "".join(f"{p:>20s}" for p in P) + "   (stall% ± CI | extra copies)")
for c in N.CONDITIONS:
    line = f"{c.label():36s}"
    for p in P:
        f = S.make_protocol(p); st, rd = [], []
        for s in range(seeds):
            m = f(trs[s % len(trs)], c, s).metrics(); st.append(m["stall_ratio"] * 100); rd.append(m["redundancy"])
        mu, hw = M.mean_ci95(st)
        line += f"{mu:6.2f}±{hw:4.2f} r{sum(rd)/len(rd):4.2f}   "
    print(line)
