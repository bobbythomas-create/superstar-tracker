#!/usr/bin/env python3
"""
Render-on-push robot. Runs ONLY local math on the committed snapshot: score -> diff
vs previous quarter -> render -> publish. No web fetching, so nothing can be blocked
or rate-limited. New quarterly data arrives as a snapshot file pushed by Claude.
"""
import os, glob, subprocess, sys, shutil
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data"); SNAPDIR = os.path.join(ROOT, "snapshots")
SITE = os.path.join(ROOT, "site"); SNAP = os.path.join(DATA, "latest_snapshot.json")
def run(*c, **k): print("+"," ".join(c)); return subprocess.run(c, check=k.get("check",True), cwd=ROOT)
os.makedirs(SITE, exist_ok=True)
run(sys.executable, "-I", "scripts/patterns.py", "data/latest_snapshot.json", "-o", "patterns.json")
# previous quarter = newest archived snapshot (the live latest is in data/, not snapshots/),
# so the most recent archive is the prior quarter for a true QoQ change view.
dated = sorted(glob.glob(os.path.join(SNAPDIR, "superstar_snapshot_*.json")))
changes = []
if len(dated) >= 1:
    run(sys.executable, "-I", "scripts/diff_snapshots.py", dated[-1], SNAP, "-o", "changes.json", check=False)
    if os.path.exists(os.path.join(ROOT, "changes.json")): changes = ["-c", "changes.json"]
run(sys.executable, "-I", "scripts/render_dashboard.py", "data/latest_snapshot.json",
    "-p", "patterns.json", *changes, "-o", "site/index.html")
print("rendered -> site/index.html")
