import re
import subprocess
import sys

ROOT = r"C:\Users\varga\HackaTum\Optive\bot-g65"
for cls in ["VEdge04", "VEntry045", "VCap80", "VAll"]:
    out = subprocess.run(
        [sys.executable, ROOT + r"\bot\backtest.py", ROOT + r"\lab_28_210008", "--strategy", f"strat_r1_var:{cls}"],
        capture_output=True, text=True,
    ).stdout
    keep = [l for l in out.splitlines() if re.search(r"PnL gesamt|Haelfte|Groesster|Max. Summe", l)]
    print("===", cls, "===")
    print("\n".join(keep), flush=True)
