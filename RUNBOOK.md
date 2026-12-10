# Runbook (plain English)

## How it works
- Each quarter, Claude fetches fresh holdings (reliably, in chat), bakes in quarter-end
  prices, and pushes one file: `data/latest_snapshot.json` (+ a dated copy in `snapshots/`).
- Pushing it triggers the robot, which scores conviction/clusters/overlap/win-rate/radar,
  compares to last quarter, rebuilds the dashboard, and publishes the public link.
- No fetching happens on GitHub, so nothing can be blocked. Very low maintenance.

## One-time setup (you)
1. Make the repo public: Settings -> General -> Danger Zone -> Change visibility -> Public.
2. Turn on the link: Settings -> Pages -> Source: GitHub Actions.
That's it. After the first run the public link appears under Settings -> Pages.

## Each quarter
- Just tell Claude "refresh the superstar tracker." Claude pushes the new snapshot and the
  dashboard updates itself. Nothing for you to click.
