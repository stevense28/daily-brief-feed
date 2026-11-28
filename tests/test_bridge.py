"""Run with:  python3 -m unittest discover -s tests"""

import copy
import json
import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bridge  # noqa: E402
from bridge import Unavailable, build, parse_orchard, parse_weather, should_run  # noqa: E402

TZ = ZoneInfo("Etc/GMT+3")  # fixed UTC-3, so tests don't depend on .env
FIXTURES = Path(__file__).resolve().parent / "fixtures"
SECRET_NAMES = ("Tree Name Alpha", "Tree Name Bravo", "Hedge Tree Name", "Somewhere Farm")


def tasks():
    return json.loads((FIXTURES / "tasks.json").read_text())


def wll(now):
    doc = json.loads((FIXTURES / "current_conditions.json").read_text())
    doc["data"]["ts"] = int(now.timestamp()) - 30
    return doc


def po(doc, today="2026-12-01"):
    return parse_orchard(doc, today)


def jobs_of(result, type_, target="trees"):
    return [j for j in result["jobs"] if j["type"] == type_ and j["target"] == target]


NOW = datetime(2026, 12, 1, 5, 20, tzinfo=TZ)


class OrchardCounts(unittest.TestCase):
    def setUp(self):
        self.r = po(tasks())

    def test_water_counts_trees_and_sums_litres_without_hedge(self):
        (w,) = jobs_of(self.r, "water")
        self.assertEqual(w, {"type": "water", "target": "trees", "trees": 3, "litres": 120})

    def test_spray_open_only_distinct_trees_per_product(self):
        sprays = {j["product"]: j["trees"] for j in jobs_of(self.r, "spray")}
        # product-a: trees 1,2 open (1 duplicated), 3 closed; hedge excluded
        # product-b: tree 4 open
        self.assertEqual(sprays, {"product-a": 2, "product-b": 1})

    def test_feed_uses_due_split_by_gate_and_counts_trees_not_feeds(self):
        (f,) = jobs_of(self.r, "feed")
        # due: 1 (gate ok, with also_due), 2 (gate ok), 3 (overdue, gate closed),
        # hedge 8 (due, gate closed). fert_counts.due == 4.
        self.assertEqual(f, {"type": "feed", "target": "trees", "trees_due": 3,
                             "trees_ready": 2, "held": "weather gate"})

    def test_feed_no_held_key_when_all_ready(self):
        d = tasks()
        for e in d["monthly"]["fertilisation"]:
            if "weather_gate" in e:
                e["weather_gate"]["ok"] = True
        (f,) = jobs_of(po(d), "feed")
        self.assertNotIn("held", f)
        self.assertEqual(f["trees_ready"], f["trees_due"])

    def test_prune_counts_entries_split_by_gate_without_hedge(self):
        (p,) = jobs_of(self.r, "prune")
        # trees 2 (gate ok) and 5 (gate closed); hedge 8 excluded
        self.assertEqual(p, {"type": "prune", "target": "trees", "trees": 2,
                             "trees_ready": 1, "held": "weather gate"})

    def test_prune_no_held_key_when_all_ready(self):
        d = tasks()
        for e in d["monthly"]["pruning"]:
            e["weather_gate"]["ok"] = True
        (p,) = jobs_of(po(d), "prune")
        self.assertEqual(p, {"type": "prune", "target": "trees", "trees": 2,
                             "trees_ready": 2})

    def test_hedge_is_separate_for_every_job_type(self):
        hedge = [j for j in self.r["jobs"] if j["target"] == "hedge"]
        self.assertEqual(hedge, [
            {"type": "water", "target": "hedge", "big": True, "litres": 80},
            {"type": "spray", "target": "hedge", "big": True, "product": "product-a"},
            {"type": "feed", "target": "hedge", "big": True, "ready": False,
             "held": "weather gate"},
            {"type": "prune", "target": "hedge", "big": True, "ready": False,
             "held": "weather gate"},
        ])
        # hedge entries come after all tree entries
        targets = [j["target"] for j in self.r["jobs"]]
        self.assertEqual(targets, sorted(targets, key=lambda t: t == "hedge"))

    def test_weather_stale_passed_through(self):
        self.assertIs(self.r["weather_stale"], False)
        d = tasks()
        bridge_path = bridge.WEATHER_STALE_PATH
        node = d
        for k in bridge_path[:-1]:
            node = node[k]
        node[bridge_path[-1]] = True
        self.assertIs(po(d)["weather_stale"], True)

    def test_spray_season_ignored(self):
        d = tasks()
        d["monthly"]["spray_season"] = "garbage"
        self.assertEqual(po(d), self.r)
        del d["monthly"]["spray_season"]
        self.assertEqual(po(d), self.r)

    def test_zero_count_types_are_omitted_and_empty_is_valid(self):
        d = tasks()
        d["daily"]["irrigation"] = []
        d["daily"]["spray"] = []
        d["monthly"]["pruning"] = []
        d["monthly"]["fertilisation"] = []
        d["monthly"]["fert_counts"]["due"] = 0
        self.assertEqual(po(d)["jobs"], [])

    def test_hedge_only_yields_no_tree_entry(self):
        d = tasks()
        d["daily"]["irrigation"] = [e for e in d["daily"]["irrigation"]
                                    if e["tree_id"] == bridge.HEDGE_TREE_ID]
        r = po(d)
        self.assertEqual(jobs_of(r, "water"), [])
        self.assertEqual(len(jobs_of(r, "water", "hedge")), 1)


class OrchardRefusesBadShapes(unittest.TestCase):
    """Any missing/renamed/mistyped field -> Unavailable, never zero jobs."""

    def assertUnavailable(self, mutate, contains=""):
        d = tasks()
        mutate(d)
        with self.assertRaises(Unavailable) as cm:
            po(d)
        self.assertIn(contains, str(cm.exception))

    def test_missing_top_level_sections(self):
        for key in ("daily", "monthly"):
            self.assertUnavailable(lambda d, k=key: d.pop(k), f"missing key: {key}")

    def test_missing_each_list(self):
        for sect, key in (("daily", "irrigation"), ("daily", "spray"),
                          ("monthly", "fertilisation"), ("monthly", "pruning"),
                          ("monthly", "fert_counts")):
            self.assertUnavailable(lambda d, s=sect, k=key: d[s].pop(k),
                                   f"missing key: {sect}.{key}")

    def test_renamed_key(self):
        def rename(d):
            d["daily"]["irrigations"] = d["daily"].pop("irrigation")
        self.assertUnavailable(rename, "missing key: daily.irrigation")

    def test_missing_fert_due_count(self):
        self.assertUnavailable(lambda d: d["monthly"]["fert_counts"].pop("due"),
                               "monthly.fert_counts.due")

    def test_missing_weather_stale(self):
        def drop(d):
            node = d
            for k in bridge.WEATHER_STALE_PATH[:-1]:
                node = node[k]
            node.pop(bridge.WEATHER_STALE_PATH[-1])
        self.assertUnavailable(drop, "weather_stale")

    def test_list_becomes_null(self):
        self.assertUnavailable(lambda d: d["daily"].__setitem__("spray", None),
                               "wrong type: daily.spray")

    def test_entry_field_missing(self):
        self.assertUnavailable(lambda d: d["daily"]["irrigation"][0].pop("dose_litres"),
                               "daily.irrigation[0].dose_litres")
        self.assertUnavailable(lambda d: d["daily"]["spray"][0].pop("open"),
                               "daily.spray[0].open")
        self.assertUnavailable(lambda d: d["daily"]["spray"][0].pop("product"),
                               "daily.spray[0].product")
        self.assertUnavailable(lambda d: d["monthly"]["pruning"][0].pop("tree_id"),
                               "monthly.pruning[0].tree_id")

    def test_open_must_be_real_bool(self):
        self.assertUnavailable(lambda d: d["daily"]["spray"][0].__setitem__("open", "yes"),
                               "wrong type")

    def test_fert_state_missing(self):
        self.assertUnavailable(
            lambda d: d["monthly"]["fertilisation"][0].pop(bridge.FERT_STATE_KEY),
            bridge.FERT_STATE_KEY)

    def test_due_entry_missing_gate(self):
        self.assertUnavailable(
            lambda d: d["monthly"]["fertilisation"][0].pop("weather_gate"),
            "weather_gate")

    def test_due_count_disagrees(self):
        self.assertUnavailable(
            lambda d: d["monthly"]["fert_counts"].__setitem__("due", 9), "disagrees")

    def test_duplicate_irrigation_tree(self):
        self.assertUnavailable(
            lambda d: d["daily"]["irrigation"].append(dict(d["daily"]["irrigation"][0])),
            "duplicate")

    def test_date_mismatch(self):
        with self.assertRaises(Unavailable) as cm:
            po(tasks(), today="2026-12-02")
        self.assertEqual(str(cm.exception), "source date mismatch")

    def test_date_missing(self):
        self.assertUnavailable(lambda d: d.pop("date"), "missing key: date")

    def test_prune_entry_missing_gate(self):
        self.assertUnavailable(lambda d: d["monthly"]["pruning"][0].pop("weather_gate"),
                               "monthly.pruning[0].weather_gate")

    def test_not_json_object(self):
        with self.assertRaises(Unavailable):
            po([])


class Weather(unittest.TestCase):
    def test_conversions(self):
        w = parse_weather(wll(NOW), NOW)
        self.assertEqual(w, {
            "rain_since_midnight_mm": 0.0,
            "rain_24hr_mm": 3.6,        # 18 clicks * 0.2 mm
            "raining_now": False,
            "humidity_pct": 82,
            "wind_avg_10min_kmh": 6.4,  # 4.0 mph
            "wind_gust_10min_kmh": 14.2,  # 8.8 mph
        })

    def test_inch_buckets(self):
        d = wll(NOW)
        c = d["data"]["conditions"][0]
        c["rain_size"] = 1
        c["rainfall_daily"] = 10
        c["rain_rate_last"] = 3
        w = parse_weather(d, NOW)
        self.assertEqual(w["rain_since_midnight_mm"], 2.5)
        self.assertTrue(w["raining_now"])

    def test_stale_reading_rejected(self):
        d = wll(NOW)
        d["data"]["ts"] -= 3600
        with self.assertRaisesRegex(Unavailable, "stale"):
            parse_weather(d, NOW)

    def test_lost_reception_rejected(self):
        d = wll(NOW)
        d["data"]["conditions"][0]["rx_state"] = 2
        with self.assertRaisesRegex(Unavailable, "reception"):
            parse_weather(d, NOW)

    def test_null_value_rejected(self):
        d = wll(NOW)
        d["data"]["conditions"][0]["hum"] = None
        with self.assertRaisesRegex(Unavailable, "hum"):
            parse_weather(d, NOW)

    def test_unknown_rain_size_rejected(self):
        d = wll(NOW)
        d["data"]["conditions"][0]["rain_size"] = 7
        with self.assertRaises(Unavailable):
            parse_weather(d, NOW)

    def test_no_outdoor_block(self):
        d = wll(NOW)
        d["data"]["conditions"] = [c for c in d["data"]["conditions"]
                                   if c["data_structure_type"] != 1]
        with self.assertRaisesRegex(Unavailable, "outdoor"):
            parse_weather(d, NOW)

    def test_station_error(self):
        d = wll(NOW)
        d["error"] = {"code": 1}
        with self.assertRaises(Unavailable):
            parse_weather(d, NOW)


class Assemble(unittest.TestCase):
    def setUp(self):
        self.w = parse_weather(wll(NOW), NOW)
        self.o = po(tasks())

    def test_shape_and_read_at(self):
        doc = build(NOW, (self.w, None), (self.o, None), None)
        self.assertEqual(list(doc), ["date", "generated", "weather_status",
                                     "orchard_status", "weather", "orchard"])
        self.assertEqual(doc["date"], "2026-12-01")
        self.assertEqual(doc["generated"], "2026-12-01T05:20:00-03:00")
        self.assertEqual(doc["weather"]["read_at"], doc["generated"])
        self.assertEqual(doc["orchard"]["read_at"], doc["generated"])
        self.assertEqual(list(doc["orchard"]), ["read_at", "weather_stale", "jobs"])

    def test_halves_fail_independently(self):
        doc = build(NOW, (None, "unreachable"), (self.o, None), None)
        self.assertEqual(doc["weather_status"], "unavailable")
        self.assertEqual(doc["weather"], {"reason": "unreachable"})
        self.assertEqual(doc["orchard_status"], "ok")
        doc = build(NOW, (self.w, None), (None, "http 401"), None)
        self.assertEqual(doc["weather_status"], "ok")
        self.assertEqual(doc["orchard"], {"reason": "http 401"})

    def test_orchard_carried_forward_same_date(self):
        first = build(NOW, (self.w, None), (self.o, None), None)
        later = NOW.replace(minute=40)
        doc = build(later, (self.w, None), (None, "unreachable"), first)
        self.assertEqual(doc["orchard_status"], "ok")
        self.assertEqual(doc["orchard"], first["orchard"])
        self.assertEqual(doc["orchard"]["read_at"], "2026-12-01T05:20:00-03:00")
        self.assertEqual(doc["weather"]["read_at"], "2026-12-01T05:40:00-03:00")

    def test_orchard_not_carried_across_midnight(self):
        yesterday = build(NOW.replace(day=1), (self.w, None), (self.o, None), None)
        tomorrow = NOW.replace(day=2)
        doc = build(tomorrow, (self.w, None), (None, "unreachable"), yesterday)
        self.assertEqual(doc["orchard_status"], "unavailable")

    def test_weather_carried_when_under_90_minutes(self):
        first = build(NOW, (self.w, None), (self.o, None), None)  # 05:20
        doc = build(NOW.replace(hour=6, minute=40), (None, "unreachable"),
                    (self.o, None), first)  # 80 min later
        self.assertEqual(doc["weather_status"], "ok")
        self.assertEqual(doc["weather"], first["weather"])
        self.assertEqual(doc["weather"]["read_at"], "2026-12-01T05:20:00-03:00")

    def test_weather_not_carried_at_or_over_90_minutes(self):
        first = build(NOW, (self.w, None), (self.o, None), None)  # 05:20
        for h, m in ((6, 50), (7, 0)):  # exactly 90, then 100 min
            doc = build(NOW.replace(hour=h, minute=m), (None, "unreachable"),
                        (self.o, None), first)
            self.assertEqual(doc["weather_status"], "unavailable")
            self.assertEqual(doc["weather"], {"reason": "unreachable"})

    def test_weather_not_carried_across_midnight(self):
        late = NOW.replace(day=1, hour=23, minute=50)
        first = build(late, (self.w, None), (self.o, None), None)
        doc = build(NOW.replace(day=2, hour=0, minute=10), (None, "unreachable"),
                    (self.o, None), first)  # only 20 min, but a new date
        self.assertEqual(doc["weather_status"], "unavailable")

    def test_carry_forward_chains_keep_original_read_at(self):
        first = build(NOW, (self.w, None), (self.o, None), None)  # 05:20
        second = build(NOW.replace(minute=40), (None, "x"), (None, "x"), first)
        third = build(NOW.replace(hour=7, minute=0), (None, "x"), (None, "x"), second)
        # weather read at 05:20 is now 100 min old -> dropped; orchard kept
        self.assertEqual(third["weather_status"], "unavailable")
        self.assertEqual(third["orchard"]["read_at"], "2026-12-01T05:20:00-03:00")

    def test_later_success_replaces_unavailable(self):
        first = build(NOW, (None, "unreachable"), (None, "unreachable"), None)
        doc = build(NOW.replace(minute=40), (self.w, None), (self.o, None), first)
        self.assertEqual((doc["weather_status"], doc["orchard_status"]), ("ok", "ok"))

    def test_no_names_leak(self):
        doc = build(NOW, (self.w, None), (self.o, None), None)
        text = json.dumps(doc)
        for name in SECRET_NAMES:
            self.assertNotIn(name, text)
        self.assertNotIn("192.168", text)

    def test_reasons_never_echo_response_content(self):
        d = tasks()
        d["daily"]["Hedge Tree Name"] = d["daily"].pop("irrigation")
        try:
            po(d)
        except Unavailable as exc:
            for name in SECRET_NAMES:
                self.assertNotIn(name, str(exc))
        else:
            self.fail("expected Unavailable")


class Window(unittest.TestCase):
    def at(self, h, m):
        return NOW.replace(hour=h, minute=m)

    def test_inside_window_always_runs(self):
        full = {"date": "2026-12-01", "weather_status": "ok", "orchard_status": "ok"}
        self.assertTrue(should_run(self.at(5, 0), full))
        self.assertTrue(should_run(self.at(7, 0), full))

    def test_before_window_never_runs(self):
        self.assertFalse(should_run(self.at(4, 30), None))

    def test_late_wake_runs_only_if_incomplete(self):
        full = {"date": "2026-12-01", "weather_status": "ok", "orchard_status": "ok"}
        part = dict(full, orchard_status="unavailable")
        old = dict(full, date="2026-11-30")
        self.assertFalse(should_run(self.at(9, 0), full))
        self.assertTrue(should_run(self.at(9, 0), part))
        self.assertTrue(should_run(self.at(9, 0), old))
        self.assertTrue(should_run(self.at(9, 0), None))


if __name__ == "__main__":
    unittest.main()
