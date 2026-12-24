import json
import tempfile
import time
import unittest
from pathlib import Path

import tracker

NOW = time.time()


class TrackerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tracker.DATA_DIR = Path(self.tmp.name) / "data"
        tracker.CLAUDE_DIR = Path(self.tmp.name) / "claude"
        self.db = tracker.connect()
        self.addCleanup(self.db.close)

    def pct(self, window="five_hour"):
        return tracker.latest(self.db, window)["pct"]

    def test_stale_readings_are_ignored(self):
        reset = NOW + 3600
        tracker.record(self.db, "five_hour", 40, reset, "claude-code", NOW)
        self.assertFalse(tracker.record(self.db, "five_hour", 30, reset + 5, "claude-code", NOW))
        self.assertFalse(tracker.record(self.db, "five_hour", 90, NOW - 1, "claude-code", NOW))
        self.assertEqual(self.pct(), 40)
        self.assertTrue(tracker.record(self.db, "five_hour", 2, reset + 18000, "claude-code", NOW))

    def test_manual_reading_can_correct_downwards(self):
        tracker.record(self.db, "five_hour", 40, NOW + 3600, "claude-code", NOW)
        tracker.log_manual(self.db, five="30", now=NOW)
        self.assertEqual(self.pct(), 30)

    def test_manual_needs_reset_only_when_unknown(self):
        with self.assertRaises(ValueError):
            tracker.log_manual(self.db, five=10, now=NOW)
        tracker.log_manual(self.db, week=10, week_resets="1d", now=NOW)
        tracker.log_manual(self.db, week=3, now=NOW + 2 * 86400)  # next week's slot is implied
        self.assertAlmostEqual(tracker.latest(self.db, "seven_day")["resets_at"], NOW + 8 * 86400)

    def test_durations(self):
        self.assertEqual(tracker.parse_duration("2 hr 15 min"), 8100)
        self.assertEqual(tracker.parse_duration("3d 4h"), 273600)
        for bad in ("", "soon", "2h banana"):
            with self.assertRaises(ValueError):
                tracker.parse_duration(bad)

    def test_daily_points_skip_baseline_and_handle_reset(self):
        r = NOW + 8 * 86400
        for pct, reset in ((50, NOW + 86400), (55, NOW + 86400), (4, r), (6, r)):
            tracker.record(self.db, "seven_day", pct, reset, "claude-code", NOW)
        self.assertEqual(sum(tracker.daily_points(self.db).values()), 11)

    def test_history_marks_gaps_partial_weeks_and_verdict(self):
        week, end = 7 * 86400, NOW + 86400
        for back, pct, before_reset in ((4, 30, 3600), (2, 40, 3600), (1, 20, 3600)):
            reset = end - back * week
            tracker.record(self.db, "seven_day", pct, reset, "claude-code", reset - before_reset)
        tracker.record(self.db, "seven_day", 5, end, "claude-code", NOW)
        h = tracker.weekly_history(self.db, NOW)
        self.assertEqual([w["pct"] for w in h], [30, None, 40, 20, 5])
        self.assertEqual([w["current"] for w in h], [False] * 4 + [True])
        u = tracker.utilisation(self.db, h, NOW)
        self.assertAlmostEqual(u["average"], 30)  # gap and current week excluded
        self.assertEqual(u["verdict"], "under")
        self.db.execute("UPDATE samples SET ts=ts-3*86400 WHERE pct=20")
        h = tracker.weekly_history(self.db, NOW)
        self.assertTrue(h[3]["partial"])
        self.assertEqual(tracker.utilisation(self.db, h, NOW)["verdict"], "unclear")

    def test_history_without_readings(self):
        h = tracker.weekly_history(self.db, NOW)
        self.assertEqual([(w["pct"], w["current"]) for w in h], [(None, True)])
        self.assertNotIn("verdict", tracker.utilisation(self.db, h, NOW))

    def add_message(self, mid, ts, output):
        self.db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?)",
                        (mid, ts, "claude-opus-5-6", "app", 0, output, 0, 0, 0))

    def test_money(self):
        week, end = 7 * 86400, NOW + 86400
        # Opus output is $20 per million. Weeks: $10 at 20% (code only), then $10 at 40% (half app).
        for back, pct in ((2, 20), (1, 40)):
            reset = end - back * week
            tracker.record(self.db, "seven_day", pct, reset, "claude-code", reset - 3600)
            self.add_message("m%d" % back, reset - 7200, 500000)
        history = tracker.weekly_history(self.db, NOW)
        tracker.set_fee(self.db, "20")
        m = tracker.money(history, tracker.get_fee(self.db), {"rate": 0.4, "points": 9})
        self.assertAlmostEqual(m["rate"], 0.5)  # the code-only week shows 0.4 is too low
        self.assertEqual([w["app_value"] for w in history[:2]], [0, 10])
        self.assertAlmostEqual(m["fee_unused_month"], 14)  # 30% used on average
        self.assertAlmostEqual(m["extra_month"], 0.5 * 70 * 52 / 12)
        self.assertEqual(m["verdict"], "code")
        self.assertIsNone(history[-1]["fee_unused"])  # this week isn't over
        r = tracker.report(self.db, now=NOW)
        self.assertEqual(sum(map(sum, r["busy"])), 2)
        self.assertAlmostEqual(sum(x["value"] for x in r["months"]), 20)
        rows = tracker.export_csv(self.db, "weekly", NOW).splitlines()
        self.assertEqual(len(rows), 4)
        self.assertIn("complete,20.0,10.0,,", rows[1])
        self.assertIn("in progress,,", rows[3])

    def test_money_without_price_or_readings(self):
        self.add_message("m", NOW - 9 * 86400, 1000)
        m = tracker.report(self.db, now=NOW)["money"]
        self.assertIsNone(m["fee"])
        self.assertNotIn("fee_unused_month", m)
        self.assertNotIn("verdict", m)
        for bad in (0, -1, "nan"):
            with self.assertRaises(ValueError):
                tracker.set_fee(self.db, bad)

    def test_scan_counts_each_message_once_and_resumes(self):
        folder = tracker.CLAUDE_DIR / "projects" / "p" / "s" / "subagents"
        folder.mkdir(parents=True)

        def line(mid, out):
            return json.dumps({"type": "assistant", "timestamp": "2026-12-23T10:00:00.000Z", "cwd": "/x/app",
                               "message": {"id": mid, "model": "claude-opus-5-6", "usage": {
                                   "input_tokens": 1000000, "output_tokens": out}}}) + "\n"
        f = folder / "a.jsonl"
        f.write_text(line("m1", 5) + line("m1", 1000000) + "not json\n" + line("m2", 1)[:40])
        tracker.scan(self.db)
        rows = self.db.execute("SELECT * FROM messages").fetchall()
        self.assertEqual([(r["id"], r["project"]) for r in rows], [("m1", "app")])
        self.assertAlmostEqual(tracker.value(rows[0]), 24)
        with f.open("a") as h:
            h.write(line("m2", 1)[40:])
        tracker.scan(self.db)
        self.assertEqual(self.db.execute("SELECT count(*) FROM messages").fetchone()[0], 2)

    def test_calibration_ignores_pauses_and_splits_usage(self):
        reset, week = NOW + 3600, NOW + 86400
        t = NOW - 3 * 3600
        # Steady Claude Code work: $1 (50k Opus output tokens) moves 5-hour by 5 and weekly by 1.
        for i in range(5):
            tracker.record(self.db, "five_hour", 5 * i, reset, "claude-code", t)
            tracker.record(self.db, "seven_day", 10 + i, week, "claude-code", t + 0.1)
            self.add_message("c%d" % i, t + 60, 50000)
            t += 600
        t += 3600  # a long pause with app use, then one more reply
        self.add_message("late", t, 50000)
        tracker.record(self.db, "five_hour", 60, reset, "claude-code", t + 1)
        tracker.record(self.db, "seven_day", 25, week, "claude-code", t + 1.1)
        r = tracker.report(self.db, now=NOW)
        self.assertAlmostEqual(r["money"]["rate"], 1)
        self.assertAlmostEqual(r["split"]["five_hour"]["code"], 30)
        self.assertAlmostEqual(r["split"]["five_hour"]["app"], 30)
        self.assertAlmostEqual(r["split"]["seven_day"]["code"], 6)
        self.assertAlmostEqual(r["history"][-1]["app_value"], 19)
        self.assertTrue(r["money"]["provisional"])
        self.assertGreater(r["money"]["app_month"], 0)

    def test_no_estimate_from_too_little_data(self):
        for i in range(3):  # only two weekly points
            tracker.record(self.db, "seven_day", 10 + i, NOW + 86400, "claude-code", NOW - 3000 + 600 * i)
            self.add_message("c%d" % i, NOW - 2940 + 600 * i, 50000)
        r = tracker.report(self.db, now=NOW)
        self.assertIsNone(r["money"]["rate"])
        self.assertNotIn("extra_month", r["money"])
        self.assertEqual(r["split"], {})

    def test_history_period(self):
        for back in range(60):
            self.add_message("d%d" % back, NOW - back * 86400 - 60, 1000)
        for span, weeks, messages in ((7, 1, 7), (30, 5, 30)):
            r = tracker.report(self.db, now=NOW, span=span)
            self.assertEqual(len(r["history"]), weeks)
            self.assertEqual(sum(map(sum, r["busy"])), messages)
            self.assertGreater(len(r["recent"]), 5)  # the Money chart keeps its own period
            self.assertAlmostEqual(sum(m["value"] for m in r["months"]), 60 * 0.02)

    def test_status_line_saves_token_details_hourly(self):
        self.assertTrue(tracker.scan_if_due(self.db, NOW))
        self.assertFalse(tracker.scan_if_due(self.db, NOW + 60))
        self.assertTrue(tracker.scan_if_due(self.db, NOW + 3601))

    def test_install_keeps_other_settings_and_foreign_status_line(self):
        path = tracker.CLAUDE_DIR / "settings.json"
        path.parent.mkdir()
        path.write_text('{"theme": "dark"}')
        tracker.cmd_install(None)
        self.assertEqual(set(json.loads(path.read_text())), {"theme", "statusLine"})
        tracker.cmd_uninstall(None)
        self.assertEqual(json.loads(path.read_text()), {"theme": "dark"})
        path.write_text('{"statusLine": {"type": "command", "command": "mine.sh"}}')
        with self.assertRaises(SystemExit):
            tracker.cmd_install(None)


if __name__ == "__main__":
    unittest.main(buffer=True)
