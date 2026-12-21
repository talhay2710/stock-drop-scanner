import datetime as dt
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import health_agent as ha  # noqa: E402


def _is_weekday(d):
    return d.isoweekday() <= 5


class HeartbeatAndRuns(unittest.TestCase):
    def test_heartbeat_thresholds(self):
        self.assertTrue(ha.eval_heartbeat(4).ok)
        self.assertTrue(ha.eval_heartbeat(20).ok)
        self.assertFalse(ha.eval_heartbeat(21).ok)
        self.assertFalse(ha.eval_heartbeat(None).ok)

    def test_runs_need_consecutive_failures(self):
        f = {"status": "completed", "conclusion": "failure"}
        s = {"status": "completed", "conclusion": "success"}
        running = {"status": "in_progress", "conclusion": None}
        self.assertFalse(ha.eval_runs([f, f, f], 3, "k", "t").ok)
        self.assertTrue(ha.eval_runs([f, s, f], 3, "k", "t").ok)
        self.assertTrue(ha.eval_runs([f, f], 3, "k", "t").ok)          # עוד לא שלוש הרצות שהושלמו
        self.assertFalse(ha.eval_runs([running, f, f, f], 3, "k", "t").ok)  # הרצה בתהליך לא נספרת
        self.assertTrue(ha.eval_runs([running, f, f], 3, "k", "t").ok)


class SignalLog(unittest.TestCase):
    TODAY = dt.date(2026, 12, 21)  # יום שני

    def _counts(self, n_last, base=40):
        c = {}
        d = self.TODAY - dt.timedelta(days=1)
        first = True
        while len(c) < 11:
            if _is_weekday(d):
                c[d.isoformat()] = n_last if first else base
                first = False
            d -= dt.timedelta(days=1)
        return c

    def test_healthy(self):
        self.assertTrue(ha.eval_signal_log(self._counts(30), self.TODAY, 10, _is_weekday).ok)

    def test_zero_last_trading_day(self):
        r = ha.eval_signal_log(self._counts(0), self.TODAY, 10, _is_weekday)
        self.assertFalse(r.ok)
        self.assertIn("2026-12-18", r.detail)  # שישי, לא שבת/ראשון

    def test_far_below_median(self):
        self.assertFalse(ha.eval_signal_log(self._counts(4), self.TODAY, 10, _is_weekday).ok)
        self.assertTrue(ha.eval_signal_log(self._counts(7), self.TODAY, 10, _is_weekday).ok)

    def test_today_empty_only_after_13(self):
        c = self._counts(30)
        self.assertTrue(ha.eval_signal_log(c, self.TODAY, 12, _is_weekday).ok)
        self.assertFalse(ha.eval_signal_log(c, self.TODAY, 13, _is_weekday).ok)
        c[self.TODAY.isoformat()] = 2
        self.assertTrue(ha.eval_signal_log(c, self.TODAY, 15, _is_weekday).ok)


class UserDbSync(unittest.TestCase):
    def _mk(self, path, positions):
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE positions (alert_id INTEGER, qty REAL)")
        c.execute("CREATE TABLE closed_trades (id INTEGER, ticker TEXT)")
        c.executemany("INSERT INTO positions VALUES (?, ?)", positions)
        c.commit()
        c.close()

    def test_same_and_different(self):
        with tempfile.TemporaryDirectory() as d:
            a, b, c = (os.path.join(d, n) for n in ("a.db", "b.db", "c.db"))
            self._mk(a, [(1, 5.0), (2, 7.0)])
            self._mk(b, [(2, 7.0), (1, 5.0)])   # אותו תוכן בסדר אחר
            self._mk(c, [(1, 5.0)])
            self.assertTrue(ha.eval_user_sync(ha.user_db_digest(a), ha.user_db_digest(b)).ok)
            r = ha.eval_user_sync(ha.user_db_digest(a), ha.user_db_digest(c))
            self.assertFalse(r.ok)
            self.assertIn("positions", r.detail)

    def test_ro_conn_cannot_write(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.db")
            self._mk(p, [(1, 1.0)])
            conn = ha.ro_conn(p)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO positions VALUES (9, 9)")
            conn.close()


class TasksCalendarDisk(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 21, 12, 0).astimezone()

    def _row(self, code=0, minutes_ago=3):
        return {"n": "T", "r": code, "t": (self.NOW - dt.timedelta(minutes=minutes_ago)).isoformat()}

    def test_tasks(self):
        self.assertTrue(ha.eval_tasks([self._row()], self.NOW).ok)
        self.assertTrue(ha.eval_tasks([self._row(267009)], self.NOW).ok)   # רץ כרגע
        self.assertFalse(ha.eval_tasks([self._row(1)], self.NOW).ok)
        self.assertFalse(ha.eval_tasks([self._row(0, 45)], self.NOW).ok)   # לא נורה

    def test_calendar(self):
        self.assertFalse(ha.eval_calendar(2026, dt.date(2026, 12, 21)).ok)
        self.assertTrue(ha.eval_calendar(2026, dt.date(2026, 12, 10)).ok)
        self.assertTrue(ha.eval_calendar(2027, dt.date(2026, 12, 21)).ok)
        self.assertFalse(ha.eval_calendar(2026, dt.date(2027, 1, 3)).ok)
        self.assertFalse(ha.eval_calendar(None, dt.date(2026, 6, 1)).ok)


class Backups(unittest.TestCase):
    def test_backup_and_prune(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "user.db")
            c = sqlite3.connect(src)
            c.execute("CREATE TABLE t (x)")
            c.execute("INSERT INTO t VALUES (1)")
            c.commit()
            c.close()
            dst = os.path.join(d, "out", "user_20261221.db")
            os.makedirs(os.path.dirname(dst))
            ha.backup_db(src, dst)
            chk = sqlite3.connect(dst)
            self.assertEqual(chk.execute("SELECT x FROM t").fetchone()[0], 1)
            chk.close()
            self.assertFalse(os.path.exists(dst + ".tmp"))
            folder = os.path.join(d, "out")
            for n in ("user_20261201.db", "user_20261210.db", "alerts_20261212.db", "alerts_20261218.db", "notes.txt"):
                open(os.path.join(folder, n), "w").close()
            removed = ha.prune_backups(folder, dt.date(2026, 12, 21))
            left = set(os.listdir(folder))
            self.assertEqual(removed, 2)  # user 20 ימים, alerts 9 ימים
            self.assertEqual(left, {"user_20261221.db", "user_20261210.db", "alerts_20261218.db", "notes.txt"})

    def test_run_backup_once_a_day(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "u.db")
            sqlite3.connect(src).close()
            state = {}
            with mock.patch.object(ha, "BACKUP_DIR", os.path.join(d, "bk")):
                self.assertTrue(ha.run_backup(state, dt.date(2026, 12, 21), {"user": src}).ok)
                self.assertEqual(state["backup_date"], "2026-12-21")
                os.remove(os.path.join(d, "bk", "user_20261221.db"))
                ha.run_backup(state, dt.date(2026, 12, 21), {"user": src})       # כבר נעשה היום
                self.assertFalse(os.path.exists(os.path.join(d, "bk", "user_20261221.db")))

    def test_backup_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(ha, "BACKUP_DIR", os.path.join(d, "bk")), mock.patch.object(ha, "backup_db", side_effect=OSError("disk")):
                src = os.path.join(d, "u.db")
                open(src, "w").close()
                r = ha.run_backup({}, dt.date(2026, 12, 21), {"user": src})
                self.assertFalse(r.ok)


class Policy(unittest.TestCase):
    T0 = dt.datetime(2026, 12, 21, 10, 0)

    def _bad(self, key="scan_heartbeat"):
        return ha.Result(key, "כותרת", False, "פירוט")

    def _ok(self, key="scan_heartbeat"):
        return ha.Result(key, "כותרת", True)

    def test_notify_only_after_threshold(self):
        s = {}
        self.assertEqual(ha.decide(s, [self._bad()], self.T0), [])                       # הרצה 1 מתוך 2
        due = ha.decide(s, [self._bad()], self.T0 + dt.timedelta(minutes=5))
        self.assertEqual([r.key for r in due], ["scan_heartbeat"])

    def test_recovery_is_silent_and_resets(self):
        s = {}
        ha.decide(s, [self._bad()], self.T0)
        self.assertEqual(ha.decide(s, [self._ok()], self.T0 + dt.timedelta(minutes=5)), [])
        self.assertNotIn("scan_heartbeat", s["checks"])
        # תקלה חדשה מתחילה מאפס, לא מחצי ספירה
        self.assertEqual(ha.decide(s, [self._bad()], self.T0 + dt.timedelta(minutes=10)), [])

    def test_no_repeat_before_interval_then_capped(self):
        s = {}
        t = self.T0
        due = ha.decide(s, [self._bad("ci_scan")], t)                          # ci_scan: מיד
        self.assertEqual(len(due), 1)
        ha.mark_notified(s, due, t)
        self.assertEqual(ha.decide(s, [self._bad("ci_scan")], t + dt.timedelta(hours=5)), [])
        for i in range(1, 4):  # שלוש תזכורות
            t2 = t + dt.timedelta(hours=6 * i)
            due = ha.decide(s, [self._bad("ci_scan")], t2)
            self.assertEqual(len(due), 1, i)
            ha.mark_notified(s, due, t2)
        self.assertEqual(ha.decide(s, [self._bad("ci_scan")], t + dt.timedelta(hours=40)), [])  # אחרי המכסה: שקט

    def test_unsent_message_is_retried(self):
        s = {}
        due = ha.decide(s, [self._bad("ci_scan")], self.T0)
        self.assertEqual(len(due), 1)           # לא קראנו mark_notified (טלגרם נכשל)
        self.assertEqual(len(ha.decide(s, [self._bad("ci_scan")], self.T0 + dt.timedelta(minutes=5))), 1)

    def test_unknown_is_ignored(self):
        s = {}
        u = ha.Result("ci_scan", "t", True, "רשת", unknown=True)
        self.assertEqual(ha.decide(s, [self._bad("ci_scan"), ], self.T0)[0].key, "ci_scan")
        ha.decide(s, [u], self.T0)
        self.assertIn("ci_scan", s["checks"])    # אי-ידיעה לא מאפסת תקלה פתוחה

    def test_message_contains_tried_fix_or_none(self):
        s = {}
        due = ha.decide(s, [self._bad("ci_scan")], self.T0)
        self.assertIn("אין תיקון אוטומטי", ha.format_message(due, s))
        s["checks"]["ci_scan"]["fix_note"] = "הפעלתי סריקה"
        msg = ha.format_message(due, s)
        self.assertIn("ניסיתי: הפעלתי סריקה", msg)
        self.assertIn("פתח איתי שיחה", msg)


class Fixes(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 21, 10, 0)

    def test_cooldown_and_daily_cap(self):
        s = {}
        self.assertTrue(ha.fix_allowed(s, "scan_heartbeat", self.NOW))
        ha.record_fix(s, "scan_heartbeat", self.NOW)
        self.assertFalse(ha.fix_allowed(s, "scan_heartbeat", self.NOW + dt.timedelta(minutes=10)))
        t = self.NOW
        for _ in range(2):
            t += dt.timedelta(minutes=31)
            self.assertTrue(ha.fix_allowed(s, "scan_heartbeat", t))
            ha.record_fix(s, "scan_heartbeat", t)
        self.assertFalse(ha.fix_allowed(s, "scan_heartbeat", t + dt.timedelta(minutes=31)))   # 3 ביום
        self.assertTrue(ha.fix_allowed(s, "scan_heartbeat", self.NOW + dt.timedelta(days=1)))

    def test_dispatch_without_token_does_nothing(self):
        with mock.patch.object(ha, "_load_token", return_value=None), mock.patch.object(ha.requests, "post") as post:
            ok, note = ha.fix_dispatch_scan()
        self.assertFalse(ok)
        post.assert_not_called()
        self.assertIn("אין טוקן", note)

    def test_dispatch_skips_when_run_in_progress(self):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"workflow_runs": [{"status": "in_progress"}]}
        with mock.patch.object(ha, "_load_token", return_value="x"), mock.patch.object(ha, "_gh_get", return_value=resp), \
                mock.patch.object(ha.requests, "post") as post:
            ok, _ = ha.fix_dispatch_scan()
        self.assertFalse(ok)
        post.assert_not_called()

    def test_dispatch_success(self):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"workflow_runs": [{"status": "completed"}]}
        with mock.patch.object(ha, "_load_token", return_value="tok"), mock.patch.object(ha, "_gh_get", return_value=resp), \
                mock.patch.object(ha.requests, "post", return_value=mock.Mock(status_code=204)) as post:
            ok, note = ha.fix_dispatch_scan()
        self.assertTrue(ok)
        url = post.call_args[0][0]
        self.assertTrue(url.endswith("/actions/workflows/scan.yml/dispatches"))
        self.assertNotIn("tok", note)

    def test_only_two_fixers_registered(self):
        self.assertEqual(set(ha.FIXERS), {"dashboard_local", "scan_heartbeat"})


class SafetyContract(unittest.TestCase):
    """האילוצים שהובטחו: בלי כתיבת git (פרט ל-fetch), בלי כתיבה ל-DB, בלי נגיעה בבודקים/קונפיג."""

    def setUp(self):
        with open(ha.__file__, encoding="utf-8") as f:
            self.src = f.read()

    def test_git_is_read_only(self):
        used = set(re.findall(r'_git\(\[\s*"([a-z-]+)"', self.src))
        self.assertTrue(used <= {"fetch", "show"}, used)
        for forbidden in ('"commit"', '"push"', '"pull"', '"checkout"', '"reset"', '"rebase"', '"merge"', '"clean"', '"add"'):
            self.assertNotIn(forbidden, self.src)

    def test_all_db_access_is_read_only(self):
        # שלוש פתיחות מותרות בלבד: ro_conn (קריאה בלבד), וקובץ הגיבוי הזמני ואימותו - שניהם קבצים שהסוכן יצר
        self.assertEqual(self.src.count("sqlite3.connect("), 3)
        self.assertIn('"?mode=ro", uri=True', self.src)
        self.assertIn('?mode=ro', self.src)

    def test_no_tester_or_config_writes(self):
        for word in ("tester_telegram", "send_to(", "config.yaml", "save_config", "write_config"):
            self.assertNotIn(word, self.src)


if __name__ == "__main__":
    unittest.main()
