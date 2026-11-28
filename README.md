# daily-brief-feed

Each morning a small script on a local machine reads a WeatherLink Live
weather station and a local task server, and publishes `daily.json` here.
A separate planner reads that file from this repo. The script only makes
outbound requests; nothing ever connects in to the machine.

## daily.json

```json
{
  "date": "2026-12-01",
  "generated": "2026-12-01T06:40:00-03:00",
  "weather_status": "ok",
  "orchard_status": "ok",
  "weather": {
    "read_at": "2026-12-01T06:40:00-03:00",
    "rain_since_midnight_mm": 0.0,
    "rain_24hr_mm": 3.6,
    "raining_now": false,
    "humidity_pct": 82,
    "wind_avg_10min_kmh": 6.4,
    "wind_gust_10min_kmh": 14.2
  },
  "orchard": {
    "read_at": "2026-12-01T05:20:00-03:00",
    "weather_stale": false,
    "jobs": [
      { "type": "water", "target": "trees", "trees": 12, "litres": 540 },
      { "type": "spray", "target": "trees", "trees": 14, "product": "..." },
      { "type": "feed",  "target": "trees", "trees_due": 18, "trees_ready": 0, "held": "weather gate" },
      { "type": "prune", "target": "trees", "trees": 1, "trees_ready": 0, "held": "weather gate" },
      { "type": "spray", "target": "hedge", "big": true, "product": "..." }
    ]
  }
}
```

Rules for readers:

- Check `weather_status` / `orchard_status` first. When a half is
  `"unavailable"` it holds only `{"reason": "..."}`.
- `read_at` is when that half was actually read. When a later run cannot
  read a source, the earlier successful half from the same date is kept
  with its original `read_at`: the orchard half at any age, the weather half
  only while it is under 90 minutes old. Nothing is carried across midnight.
- Job types with nothing to do are omitted, so `"jobs": []` with status
  `"ok"` means a genuinely empty day.
- Feed and prune are split by the source's weather gate into ready vs held;
  `held` appears only when at least one tree is held.
- The orchard half is refused (`"source date mismatch"`) if the task
  server's reply is not dated today.
- Hedge jobs (`"target": "hedge"`, `"big": true`) are excluded from tree
  counts and carry the same extra field as their type (`litres`, `product`,
  or `ready`/`held` for feed and prune).

## Setup

1. `cp .env.example .env` and fill it in (it is gitignored).
2. Check by hand: `python3 bridge.py --dry-run`
3. Tests: `python3 -m unittest discover -s tests`
4. Schedule: `./install.sh` (remove with `./install.sh --uninstall`).
   Runs at 05:00, 05:20 … 07:00. If the machine was asleep, launchd runs
   once on wake; outside the window that run only proceeds when today's
   file is still incomplete.

The script commits and pushes `daily.json` only when its content (ignoring
`generated`) changed. Log: `~/Library/Logs/daily-brief-feed.log`.

If weather works by hand but is `unreachable` under the scheduler, macOS
may be blocking LAN access: allow Python under System Settings → Privacy &
Security → Local Network.
