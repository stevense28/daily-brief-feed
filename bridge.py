#!/usr/bin/env python3
"""Collect this morning's weather and task counts and publish daily.json.

Two independent halves:
  weather  - WeatherLink Live local API (no auth, LAN only)
  orchard  - local task server /api/tasks (basic auth)

Each half is either fully validated and "ok", or "unavailable" with a short
reason. A half is never filled with zeros or guesses because a field was
missing. Only outbound connections are made; nothing listens.

Standard library only, so the scheduler needs no virtualenv.
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parent
OUT_PATH = ROOT / "daily.json"
ENV_PATH = ROOT / ".env"

TASKS_URL = "http://localhost:8000/api/tasks"
HTTP_TIMEOUT_S = 10
MAX_BODY_BYTES = 5_000_000

# Scheduled runs happen 05:00-07:00. A run woken outside that (launchd fires
# a missed slot once on wake) only proceeds if today's file is incomplete,
# and never before WINDOW_START.
WINDOW_START = time(5, 0)
WINDOW_END = time(7, 10)

# Station reading older than this is treated as stale -> unavailable.
WEATHER_MAX_AGE_S = 15 * 60
WEATHER_MAX_FUTURE_S = 5 * 60

# The hedge is a single tree_id in the task data. It is reported as its own
# job (target "hedge", big true) and left out of tree counts.
HEDGE_TREE_ID = 8

# When a half's read fails, an earlier ok result from the SAME date is kept
# (with its original read_at) if it is younger than the limit here, in
# seconds; None means no age limit. Weather is capped because rain that fell
# since the last good read would not show up.
CARRY_FORWARD_MAX_AGE_S = {"orchard": None, "weather": 90 * 60}

# WeatherLink rain_size codes -> mm per bucket click.
RAIN_MM_PER_CLICK = {1: 0.254, 2: 0.2, 3: 0.1, 4: 0.0254}
MPH_TO_KMH = 1.609344

# Fertilisation entries whose state is one of these count as due. Other
# states seen: "done", "stage_blocked". fert_counts.due covers both of these.
FERT_STATE_KEY = "state"
FERT_DUE_STATES = frozenset({"due", "overdue"})

# Where weather_stale lives in the /api/tasks response (key path from root).
WEATHER_STALE_PATH = ("weather_stale",)

HELD_REASON = "weather gate"


# --------------------------------------------------------------------------
# helpers


class Unavailable(Exception):
    """A half could not be produced. str(exc) is a short, publishable label.

    Labels are built only from constants and key paths in this file, never
    from response content, so they cannot leak names, IPs or credentials.
    """


def log(msg: str) -> None:
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"{stamp} {msg}", flush=True)


def load_env(path: Path = ENV_PATH) -> dict[str, str]:
    env: dict[str, str] = {}
    if path.exists():
        for raw in path.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            env[key.strip()] = value
    for key in ("WLL_IP", "WLL_TXID", "APP_USERNAME", "APP_PASSWORD", "LOCAL_TZ"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


# Never use a proxy: every call here is to localhost or the LAN.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch_json(url: str, headers: dict[str, str] | None = None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with _OPENER.open(req, timeout=HTTP_TIMEOUT_S) as resp:
            body = resp.read(MAX_BODY_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise Unavailable(f"http {exc.code}") from None
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError):
        raise Unavailable("unreachable") from None
    if len(body) > MAX_BODY_BYTES:
        raise Unavailable("response too large")
    try:
        return json.loads(body)
    except ValueError:
        raise Unavailable("response not json") from None


def _where(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def need(obj, key: str, kind, path: str = ""):
    """Return obj[key], requiring it to exist and be of `kind`."""
    if not isinstance(obj, dict):
        raise Unavailable(f"shape: {path or 'root'} is not an object")
    if key not in obj:
        raise Unavailable(f"missing key: {_where(path, key)}")
    value = obj[key]
    ok = _is_number(value) if kind == "number" else (
        isinstance(value, kind) and not (kind is int and isinstance(value, bool))
    )
    if not ok:
        raise Unavailable(f"wrong type: {_where(path, key)}")
    return value


def _is_number(value) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def need_path(obj, keys: tuple[str, ...], kind):
    path = ""
    for key in keys[:-1]:
        obj = need(obj, key, dict, path)
        path = _where(path, key)
    return need(obj, keys[-1], kind, path)


def _num_out(value: float):
    """Round to 1 dp; emit an int when whole (540 rather than 540.0)."""
    value = round(value, 1)
    return int(value) if value == int(value) else value


# --------------------------------------------------------------------------
# weather


def read_weather(env: dict[str, str], now: datetime) -> dict:
    ip = env.get("WLL_IP", "")
    if not ip:
        raise Unavailable("not configured")
    doc = fetch_json(f"http://{ip}/v1/current_conditions")
    return parse_weather(doc, now, env.get("WLL_TXID", ""))


def parse_weather(doc, now: datetime, txid: str = "") -> dict:
    if isinstance(doc, dict) and doc.get("error") not in (None, "", {}):
        raise Unavailable("station reported an error")
    data = need(doc, "data", dict)
    ts = need(data, "ts", "number", "data")
    age = now.timestamp() - ts
    if age > WEATHER_MAX_AGE_S or age < -WEATHER_MAX_FUTURE_S:
        raise Unavailable("station reading stale")
    conditions = need(data, "conditions", list, "data")

    outdoor = [
        c for c in conditions
        if isinstance(c, dict) and c.get("data_structure_type") == 1
    ]
    if txid:
        outdoor = [c for c in outdoor if str(c.get("txid")) == txid]
    if not outdoor:
        raise Unavailable("no outdoor sensor block")
    if len(outdoor) > 1:
        raise Unavailable("several outdoor sensor blocks; set WLL_TXID")
    c = outdoor[0]
    p = "data.conditions[outdoor]"

    # rx_state: 0 synced, 1 rescanning, 2 lost. Values are frozen when not 0.
    rx = c.get("rx_state")
    if rx is not None and rx != 0:
        raise Unavailable("outdoor sensor not in reception")

    rain_size = need(c, "rain_size", int, p)
    if rain_size not in RAIN_MM_PER_CLICK:
        raise Unavailable("unknown rain_size")
    mm = RAIN_MM_PER_CLICK[rain_size]

    rain_daily = need(c, "rainfall_daily", "number", p)
    rain_24h = need(c, "rainfall_last_24_hr", "number", p)
    rain_rate = need(c, "rain_rate_last", "number", p)
    hum = need(c, "hum", "number", p)
    wind_avg = need(c, "wind_speed_avg_last_10_min", "number", p)
    wind_gust = need(c, "wind_speed_hi_last_10_min", "number", p)

    for label, v in (("rainfall_daily", rain_daily), ("rainfall_last_24_hr", rain_24h),
                     ("rain_rate_last", rain_rate), ("wind_speed_avg_last_10_min", wind_avg),
                     ("wind_speed_hi_last_10_min", wind_gust)):
        if v < 0:
            raise Unavailable(f"out of range: {p}.{label}")
    if not 0 <= hum <= 100:
        raise Unavailable(f"out of range: {p}.hum")

    return {
        "rain_since_midnight_mm": round(rain_daily * mm, 1),
        "rain_24hr_mm": round(rain_24h * mm, 1),
        "raining_now": rain_rate > 0,
        "humidity_pct": int(round(hum)),
        "wind_avg_10min_kmh": round(wind_avg * MPH_TO_KMH, 1),
        "wind_gust_10min_kmh": round(wind_gust * MPH_TO_KMH, 1),
    }


# --------------------------------------------------------------------------
# orchard


def read_orchard(env: dict[str, str], today: str) -> dict:
    user, pw = env.get("APP_USERNAME", ""), env.get("APP_PASSWORD", "")
    if not user or not pw:
        raise Unavailable("not configured")
    token = base64.b64encode(f"{user}:{pw}".encode()).decode()
    doc = fetch_json(TASKS_URL, {"Authorization": f"Basic {token}",
                                 "Accept": "application/json"})
    return parse_orchard(doc, today)


def _tree_id(entry, path: str) -> int:
    return need(entry, "tree_id", int, path)


def parse_orchard(doc, today: str) -> dict:
    """Validate the whole response first, then count. Raises Unavailable.

    `today` is the local ISO date; a reply dated otherwise (a stuck or
    cached server) is refused rather than publishing another day's jobs.
    """
    if need(doc, "date", str) != today:
        raise Unavailable("source date mismatch")
    daily = need(doc, "daily", dict)
    monthly = need(doc, "monthly", dict)
    irrigation = need(daily, "irrigation", list, "daily")
    spray = need(daily, "spray", list, "daily")
    fert = need(monthly, "fertilisation", list, "monthly")
    fert_counts = need(monthly, "fert_counts", dict, "monthly")
    due_count = need(fert_counts, "due", int, "monthly.fert_counts")
    pruning = need(monthly, "pruning", list, "monthly")
    weather_stale = need_path(doc, WEATHER_STALE_PATH, bool)
    # monthly.spray_season is deliberately never read.

    jobs: list[dict] = []
    hedge_jobs: list[dict] = []

    # water: one entry per tree
    water_trees: set[int] = set()
    litres = 0.0
    hedge_litres = None
    for i, e in enumerate(irrigation):
        p = f"daily.irrigation[{i}]"
        tid = _tree_id(e, p)
        dose = need(e, "dose_litres", "number", p)
        if dose < 0:
            raise Unavailable(f"out of range: {p}.dose_litres")
        if tid in water_trees or (tid == HEDGE_TREE_ID and hedge_litres is not None):
            raise Unavailable("duplicate tree in daily.irrigation")
        if tid == HEDGE_TREE_ID:
            hedge_litres = dose
        else:
            water_trees.add(tid)
            litres += dose
    if water_trees:
        jobs.append({"type": "water", "target": "trees",
                     "trees": len(water_trees), "litres": _num_out(litres)})
    if hedge_litres is not None:
        hedge_jobs.append({"type": "water", "target": "hedge", "big": True,
                           "litres": _num_out(hedge_litres)})

    # spray: one entry per tree+product; open ones only; distinct trees
    by_product: dict[str, set[int]] = {}
    for i, e in enumerate(spray):
        p = f"daily.spray[{i}]"
        tid = _tree_id(e, p)
        product = need(e, "product", str, p).strip()
        is_open = need(e, "open", bool, p)
        if not product:
            raise Unavailable(f"empty value: {p}.product")
        if is_open:
            by_product.setdefault(product, set()).add(tid)
    for product in sorted(by_product):
        trees = by_product[product]
        others = trees - {HEDGE_TREE_ID}
        if others:
            jobs.append({"type": "spray", "target": "trees",
                         "trees": len(others), "product": product})
        if HEDGE_TREE_ID in trees:
            hedge_jobs.append({"type": "spray", "target": "hedge", "big": True,
                               "product": product})

    # feed: fert_counts.due is the authority; entries split it ready/held.
    due_ready: dict[int, bool] = {}
    for i, e in enumerate(fert):
        p = f"monthly.fertilisation[{i}]"
        tid = _tree_id(e, p)
        state = need(e, FERT_STATE_KEY, str, p)
        if state not in FERT_DUE_STATES:
            continue
        gate = need(e, "weather_gate", dict, p)
        ok = need(gate, "ok", bool, f"{p}.weather_gate")
        # also_due is a second feed for the same tree: counted once.
        if tid in due_ready:
            due_ready[tid] = due_ready[tid] and ok
        else:
            due_ready[tid] = ok
    if len(due_ready) != due_count:
        raise Unavailable("monthly.fert_counts.due disagrees with due entries")
    hedge_feed = due_ready.pop(HEDGE_TREE_ID, None)
    if due_ready:
        ready = sum(1 for ok in due_ready.values() if ok)
        job = {"type": "feed", "target": "trees",
               "trees_due": len(due_ready), "trees_ready": ready}
        if ready < len(due_ready):
            job["held"] = HELD_REASON
        jobs.append(job)
    if hedge_feed is not None:
        job = {"type": "feed", "target": "hedge", "big": True, "ready": hedge_feed}
        if not hedge_feed:
            job["held"] = HELD_REASON
        hedge_jobs.append(job)

    # prune: count entries, split ready/held by weather_gate like feed
    prune_trees = prune_ready = 0
    hedge_prune = None
    for i, e in enumerate(pruning):
        p = f"monthly.pruning[{i}]"
        tid = _tree_id(e, p)
        gate = need(e, "weather_gate", dict, p)
        ok = need(gate, "ok", bool, f"{p}.weather_gate")
        if tid == HEDGE_TREE_ID:
            hedge_prune = ok if hedge_prune is None else (hedge_prune and ok)
        else:
            prune_trees += 1
            prune_ready += ok
    if prune_trees:
        job = {"type": "prune", "target": "trees",
               "trees": prune_trees, "trees_ready": prune_ready}
        if prune_ready < prune_trees:
            job["held"] = HELD_REASON
        jobs.append(job)
    if hedge_prune is not None:
        job = {"type": "prune", "target": "hedge", "big": True, "ready": hedge_prune}
        if not hedge_prune:
            job["held"] = HELD_REASON
        hedge_jobs.append(job)

    return {"weather_stale": weather_stale, "jobs": jobs + hedge_jobs}


# --------------------------------------------------------------------------
# assembling daily.json


def load_previous(path: Path = OUT_PATH) -> dict | None:
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _carriable(name: str, previous: dict | None, now: datetime) -> bool:
    """True if previous holds an ok `name` half read earlier today, within
    that half's carry-forward age limit."""
    if name not in CARRY_FORWARD_MAX_AGE_S or previous is None:
        return False
    if previous.get("date") != now.date().isoformat():
        return False
    half = previous.get(name)
    if previous.get(f"{name}_status") != "ok" or not isinstance(half, dict):
        return False
    try:
        read_at = datetime.fromisoformat(half["read_at"])
    except (KeyError, TypeError, ValueError):
        return False
    if read_at.tzinfo is None:
        return False
    age = (now - read_at).total_seconds()
    if read_at.astimezone(now.tzinfo).date() != now.date() or age < 0:
        return False
    limit = CARRY_FORWARD_MAX_AGE_S[name]
    return limit is None or age < limit


def build(now: datetime, weather: tuple, orchard: tuple, previous: dict | None) -> dict:
    """weather / orchard are (half_dict, None) on success or (None, reason)."""
    today = now.date().isoformat()
    stamp = now.isoformat(timespec="seconds")
    doc = {"date": today, "generated": stamp}
    halves = {}
    for name, (half, reason) in (("weather", weather), ("orchard", orchard)):
        if half is not None:
            doc[f"{name}_status"] = "ok"
            halves[name] = {"read_at": stamp, **half}
            continue
        if _carriable(name, previous, now):
            doc[f"{name}_status"] = "ok"
            halves[name] = previous[name]
        else:
            doc[f"{name}_status"] = "unavailable"
            halves[name] = {"reason": reason}
    doc.update(halves)
    return doc


def _sans_generated(doc: dict | None) -> dict | None:
    if doc is None:
        return None
    return {k: v for k, v in doc.items() if k != "generated"}


def write_atomic(path: Path, doc: dict) -> None:
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".daily-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# --------------------------------------------------------------------------
# git


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                          text=True, timeout=120)


def committed_doc() -> dict | None:
    r = git("show", f"HEAD:{OUT_PATH.name}")
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except ValueError:
        return None


def publish(doc: dict) -> None:
    if _sans_generated(doc) != _sans_generated(committed_doc()):
        r = git("add", "--", OUT_PATH.name)
        if r.returncode == 0:
            r = git("commit", "-m", f"daily {doc['generated']}", "--", OUT_PATH.name)
        if r.returncode != 0:
            log(f"git commit failed: {r.stderr.strip()}")
            return
        log("committed")
    ahead = git("rev-list", "--count", "@{u}..HEAD")
    if ahead.returncode != 0:
        log(f"git upstream check failed: {ahead.stderr.strip()}")
        return
    if ahead.stdout.strip() == "0":
        log("nothing to push")
        return
    r = git("push", "--quiet")
    log("pushed" if r.returncode == 0 else f"git push failed: {r.stderr.strip()}")


# --------------------------------------------------------------------------
# main


def should_run(now: datetime, previous: dict | None) -> bool:
    t = now.time()
    if t < WINDOW_START:
        return False
    if t <= WINDOW_END:
        return True
    complete = (
        previous is not None
        and previous.get("date") == now.date().isoformat()
        and previous.get("weather_status") == "ok"
        and previous.get("orchard_status") == "ok"
    )
    return not complete


def _attempt(fn, *args) -> tuple:
    try:
        return fn(*args), None
    except Unavailable as exc:
        return None, str(exc)
    except Exception as exc:  # never let one half take down the other
        log(f"unexpected {type(exc).__name__} in {fn.__name__}")
        return None, "internal error"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="print the result; do not write or push")
    ap.add_argument("--force", action="store_true",
                    help="run even outside the morning window")
    ap.add_argument("--tasks-json", type=Path,
                    help="read the task response from a file instead of the server")
    args = ap.parse_args(argv)

    env = load_env()
    try:
        tz = ZoneInfo(env.get("LOCAL_TZ", ""))
    except (ZoneInfoNotFoundError, ValueError):
        log("LOCAL_TZ missing or invalid in .env; refusing to date-stamp")
        return 2
    now = datetime.now(tz)
    previous = load_previous()

    if not (args.force or args.dry_run or should_run(now, previous)):
        log("outside window and today's file is complete; skipping")
        return 0

    today = now.date().isoformat()
    weather = _attempt(read_weather, env, now)
    if args.tasks_json:
        orchard = _attempt(
            lambda: parse_orchard(json.loads(args.tasks_json.read_text()), today))
    else:
        orchard = _attempt(read_orchard, env, today)
    doc = build(now, weather, orchard, previous)
    log(f"weather={doc['weather_status']} orchard={doc['orchard_status']}"
        + (f" (weather: {weather[1]})" if weather[1] else "")
        + (f" (orchard: {orchard[1]})" if orchard[1] else ""))

    if args.dry_run:
        print(json.dumps(doc, indent=2, ensure_ascii=False))
        return 0

    if _sans_generated(doc) != _sans_generated(previous):
        write_atomic(OUT_PATH, doc)
    publish(load_previous() or doc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
