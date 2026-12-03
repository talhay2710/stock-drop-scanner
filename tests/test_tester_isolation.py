"""בדיקות בידוד לאתרי הבודקים (בלי רשת): הנתונים האישיים של הבעלים לא מגיעים לעותק של הבודק בשום מצב.
מקור: ב-17.11.2026 נמצא אתר בודק שהציג אחזקות ועסקאות אמיתיות כי העותק שלו נשאר "גולמי" (קטיעה בין ההעתקה לניקוי).
מאז הפיצול (19.11.2026) נתוני הבעלים ב-user.db ולא ב-alerts.db; הבודק מקבל עותק נתוני סריקה נקי (alerts_tester.db) ו-user_tester.db משלו.
הרצה: python -m unittest tests.test_tester_isolation -v"""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src import config, store


def _make_source(path: str) -> None:
    """מסד מקור קטן: שלוש התראות, אחת מהן אחזקה של הבעלים (user.db + מצב הסורק), ועסקה סגורה אחת של הבעלים."""
    conn = store.get_conn(path)
    for i, (ticker, date) in enumerate((("AAA.TA", "2026-11-10"), ("BBB.TA", "2026-11-11"), ("CCC.TA", "2026-11-12")), 1):
        conn.execute(
            "INSERT INTO alerts (scan_date, scan_ts, ticker, index_name, pct_change, last_close, prev_close, reason_text) "
            "VALUES (?, ?, ?, 'TA35', -4.0, 10.0, 10.4, 'x')", (date, date + "T10:00:00", ticker))
    conn.commit()
    store.mark_as_bought(conn, 1, 10.0, 100.0, "2026-11-12T10:00:00", 9.0)
    store.sync_holding_state(conn)  # holding_state לאחזקה של הבעלים (בצד הסורק)
    store.add_price_alert(conn, "AAA.TA", "איי", "TA35", 12.0, "above")
    conn.execute("INSERT INTO main.price_alert_triggers (price_alert_id, triggered_at) VALUES (1, '2026-11-12T10:00:00')")
    store.add_watchlist_item(conn, "BBB.TA", "בי", "TA35", 10.0)
    store.save_closed_trade(conn, {
        "alert_id": 2, "ticker": "BBB.TA", "company_name": "בי", "index_name": "TA35", "currency": "ILS",
        "entry_price": 10.0, "qty": 50.0, "entry_at": "2026-11-11T10:00:00", "exit_price": 11.0,
        "exit_at": "2026-11-12T10:00:00", "forecast_entry_limit": None, "forecast_target": None, "forecast_stop": None,
        "forecast_score": None, "forecast_verdict": None, "holding_days": 2, "gross_pnl": 50.0, "net_pnl": 40.0,
        "net_pct": 8.0, "is_manual_trade": False,
    })
    conn.commit()
    conn.close()


class TesterDbIsolation(unittest.TestCase):
    """alerts_tester.db = עותק נתוני סריקה נקי (גם ממצב הסורק לאחזקות הבעלים); נתוני הבודק ב-user_tester.db."""

    def setUp(self):
        # בדיקת הטאבים (Streamlit) טוענת מחדש את מודולי src; config.py מייבא את store בזמן ריצה, אז עובדים מול המודולים הנוכחיים
        global config, store
        import importlib
        config, store = importlib.import_module("src.config"), importlib.import_module("src.store")
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "alerts.db")
        _make_source(self.src)
        self._root = config.ROOT_DIR
        config.ROOT_DIR = self.tmp
        config._tester_verified_src_mtime = None
        self.dst = os.path.join(self.tmp, "alerts_tester.db")
        self.user_tester = os.path.join(self.tmp, "user_tester.db")

    def tearDown(self):
        config.ROOT_DIR = self._root
        config._tester_verified_src_mtime = None
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _tester_view(self):
        conn = store.get_conn(config._tester_db(self.src))
        try:
            return (len(store.get_bought_holdings(conn)), len(store.get_closed_trades(conn)), len(store.get_watchlist(conn)),
                    conn.execute("SELECT COUNT(*) FROM main.holding_state").fetchone()[0],
                    conn.execute("SELECT COUNT(*) FROM main.price_alert_triggers").fetchone()[0])
        finally:
            conn.close()

    def test_owner_data_exists_in_source(self):  # בטיחות הבדיקה עצמה: המקור באמת מכיל נתוני בעלים
        conn = store.get_conn(self.src)
        self.assertEqual((len(store.get_bought_holdings(conn)), len(store.get_closed_trades(conn)), len(store.get_watchlist(conn))), (1, 1, 1))
        conn.close()

    def test_fresh_tester_sees_nothing_of_owner(self):
        self.assertEqual(self._tester_view(), (0, 0, 0, 0, 0))
        self.assertTrue(os.path.exists(self.user_tester))
        self.assertFalse(config._tester_contaminated(self.dst))

    def test_tester_never_touches_owner_user_db(self):
        before = open(os.path.join(self.tmp, "user.db"), "rb").read()
        self._tester_view()
        self.assertEqual(open(os.path.join(self.tmp, "user.db"), "rb").read(), before)

    def test_raw_copy_is_rebuilt(self):
        shutil.copyfile(self.src, self.dst)  # עותק גולמי עם מצב האחזקות/התראות המחיר של הבעלים
        with open(self.dst + ".src", "w") as f:
            f.write(str(os.path.getmtime(self.src)))
        self.assertTrue(config._tester_contaminated(self.dst))
        self.assertEqual(self._tester_view(), (0, 0, 0, 0, 0))

    def test_testers_own_data_survives_refresh(self):
        self._tester_view()
        conn = store.get_conn(self.dst)
        store.add_watchlist_item(conn, "ZZZ.TA", "זי", "TA35", 1.0)
        conn.close()
        os.utime(self.src, (os.path.getatime(self.src), os.path.getmtime(self.src) + 100))
        config._tester_verified_src_mtime = None
        self.assertEqual(self._tester_view(), (0, 0, 1, 0, 0))

    def test_new_owner_purchase_after_copy_does_not_leak(self):
        self._tester_view()
        conn = store.get_conn(self.src)  # הבעלים קונה התראה חדשה אחרי יצירת העותק
        conn.execute("INSERT INTO alerts (scan_date, scan_ts, ticker, index_name, pct_change, last_close, prev_close, reason_text) "
                     "VALUES ('2026-11-13','2026-11-13T10:00:00','DDD.TA','TA35',-4.0,10.0,10.4,'x')")
        conn.commit()
        store.mark_as_bought(conn, conn.execute("SELECT MAX(id) FROM alerts").fetchone()[0], 10.0, 10.0, "2026-11-13T11:00:00", 9.0)
        store.sync_holding_state(conn)
        conn.close()
        os.utime(self.src, (os.path.getatime(self.src), os.path.getmtime(self.src) + 200))
        config._tester_verified_src_mtime = None
        self.assertEqual(self._tester_view(), (0, 0, 0, 0, 0))

    def test_source_with_old_layout_owner_data_is_cleaned(self):
        """מקור ישן (לפני הסרת העמודות, 3.12.2026) שעדיין מכיל נתוני בעלים בתוך alerts.db: העותק של הבודק מנוקה מהם."""
        c = sqlite3.connect(self.src)
        c.execute("ALTER TABLE alerts ADD COLUMN bought INTEGER DEFAULT 0")
        c.execute("ALTER TABLE alerts ADD COLUMN actual_entry_price REAL")
        c.execute("UPDATE alerts SET bought = 1, actual_entry_price = 10.0 WHERE id = 1")
        c.execute("CREATE TABLE closed_trades (id INTEGER PRIMARY KEY, ticker TEXT)")
        c.execute("INSERT INTO closed_trades (ticker) VALUES ('BBB.TA')")
        c.commit()
        c.close()
        out = config._tester_db(self.src)
        c = sqlite3.connect(out)
        try:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM alerts WHERE bought = 1").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM closed_trades").fetchone()[0], 0)
        finally:
            c.close()
        self.assertEqual(self._tester_view(), (0, 0, 0, 0, 0))


if __name__ == "__main__":
    unittest.main()
