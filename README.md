# superstar-tracker
Quarterly dashboard of Indian superstar investor + FII holdings (Sep 2026 baseline).
The robot here does NO web fetching: Claude pushes a fresh snapshot each quarter and
the robot scores, diffs vs last quarter, renders and publishes to GitHub Pages.
Dashboard: data/latest_snapshot.json -> site/index.html. See RUNBOOK.md.
