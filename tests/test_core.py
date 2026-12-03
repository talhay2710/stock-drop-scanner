"""בדיקות אופליין (בלי רשת) לתקלות שכבר קרו בפועל - כל בדיקה מתועדת לפי התקלה שהיא
מגינה מפניה. הרצה: python -m unittest discover -s tests -v"""
import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import market_data, notifier, schedule_guard, store
from src.market_hours import is_trading_day


class HolidayCalendar(unittest.TestCase):
    def test_tase_holiday_is_closed_but_us_is_open(self):
        # 2.10.2026 - חג בת"א, יום מסחר רגיל בארה"ב
        self.assertFalse(is_trading_day("IL", dt.date(2026, 10, 2)))
        self.assertTrue(is_trading_day("US", dt.date(2026, 10, 2)))

    def test_regular_monday_is_trading_day(self):
        self.assertTrue(is_trading_day("IL", dt.date(2026, 10, 5)))

    def test_expected_prev_close_skips_tase_holiday(self):
        # אחרי 2.10 (חג) ה"אתמול" של 5.10 הוא 1.10 - אחרת כל מניה תסומן כפער
        self.assertEqual(market_data._expected_last_close_date(dt.date(2026, 10, 5), "X.TA"), dt.date(2026, 10, 1))
        self.assertEqual(market_data._expected_last_close_date(dt.date(2026, 10, 5), ""), dt.date(2026, 10, 2))


class ThinPrint(unittest.TestCase):
    # 5.10.2026 סאמיט: עסקה של 21 מניות הפכה ל"ירידה" של 3.8%
    def _rows(self, vol, date):
        return [dict(ticker="SMT.TA", last_volume=vol, avg_volume_20d=45000, last_close_date=date)]

    def test_tiny_volume_while_market_open_is_flagged(self):
        rows = self._rows(21, dt.datetime.now(market_data.ZoneInfo("Asia/Jerusalem")).date())
        with mock.patch.object(market_data, "is_market_open", return_value=True):
            market_data._flag_thin_prints(rows)
        self.assertTrue(rows[0]["thin_print"])

    def test_normal_volume_not_flagged(self):
        rows = self._rows(3000, dt.datetime.now(market_data.ZoneInfo("Asia/Jerusalem")).date())
        with mock.patch.object(market_data, "is_market_open", return_value=True):
            market_data._flag_thin_prints(rows)
        self.assertFalse(rows[0]["thin_print"])

    def test_market_closed_not_flagged(self):
        rows = self._rows(21, dt.date.today())
        with mock.patch.object(market_data, "is_market_open", return_value=False):
            market_data._flag_thin_prints(rows)
        self.assertFalse(rows[0]["thin_print"])


class BidCrossCheck(unittest.TestCase):
    def _run(self, info, price):
        fake = mock.Mock()
        fake.info = info
        with mock.patch.object(market_data.yf, "Ticker", return_value=fake):
            return market_data.find_prints_below_bid([("SMT.TA", price)])

    def test_price_below_bid_is_rejected(self):
        self.assertIn("SMT.TA", self._run({"bid": 4137, "ask": 4175}, 40.55))

    def test_price_inside_spread_passes(self):
        self.assertEqual(self._run({"bid": 4137, "ask": 4175}, 41.5), {})

    def test_missing_or_crossed_book_is_not_blocked(self):
        self.assertEqual(self._run({}, 40.55), {})
        self.assertEqual(self._run({"bid": 4200, "ask": 4100}, 40.55), {})


class SummaryDelivery(unittest.TestCase):
    def setUp(self):
        self.conn = store.get_conn(os.path.join(tempfile.mkdtemp(), "t.db"))

    def _send(self, msg_id, enabled=True, active=True, kind="daily"):
        with mock.patch.object(notifier, "notify_typed", return_value=msg_id), \
             mock.patch.object(notifier, "is_message_type_enabled", return_value=enabled), \
             mock.patch.object(notifier, "telegram_active", return_value=active):
            return schedule_guard.send_and_mark(self.conn, {}, kind, "daily_summary", "x", "t")

    def test_failed_send_is_not_marked_sent(self):
        self.assertFalse(self._send(None))
        self.assertFalse(schedule_guard.already_sent_today(self.conn, "daily"))

    def test_successful_send_is_marked(self):
        self.assertTrue(self._send(123))
        self.assertTrue(schedule_guard.already_sent_today(self.conn, "daily"))

    def test_disabled_type_or_inactive_telegram_is_marked(self):
        self.assertTrue(self._send(None, enabled=False, kind="a"))
        self.assertTrue(self._send(None, active=False, kind="b"))


class AlertRollback(unittest.TestCase):
    def setUp(self):
        self.conn = store.get_conn(os.path.join(tempfile.mkdtemp(), "t.db"))

    def _insert(self, ticker, pct, msg_id=None):
        self.conn.execute(
            "INSERT INTO alerts(scan_date,scan_ts,ticker,index_name,pct_change,last_close,prev_close,reasons_json,telegram_message_id)"
            " VALUES('2026-10-05','x',?,'TA35',?,1,1,'[]',?)", (ticker, pct, msg_id))
        self.conn.commit()

    def test_new_row_is_deleted_on_restore(self):
        self._insert("AAA.TA", -5)
        store.restore_alert(self.conn, "2026-10-05", "AAA.TA", None)
        self.assertIsNone(store.get_todays_alert_pct(self.conn, "AAA.TA", "2026-10-05"))

    def test_existing_row_returns_to_previous_state(self):
        self._insert("BBB.TA", -4, 77)
        snap = store.snapshot_alert(self.conn, "2026-10-05", "BBB.TA")
        self.conn.execute("UPDATE alerts SET pct_change=-9 WHERE ticker='BBB.TA'")
        self.conn.commit()
        store.restore_alert(self.conn, "2026-10-05", "BBB.TA", snap)
        self.assertEqual(store.get_todays_alert_pct(self.conn, "BBB.TA", "2026-10-05"), -4)
        self.assertEqual(store.get_todays_telegram_message_id(self.conn, "BBB.TA", "2026-10-05"), 77)


class ExcludedAlerts(unittest.TestCase):
    def test_exclusion_list_loaded(self):
        ids = store.excluded_alert_ids()
        self.assertEqual(len(ids), 18)  # 16 baseline-corrected + 2 manual position entries (LUMI/POLI, 28.10.2026)
        self.assertIn("NOT IN", store.exclusion_clause())


class HoleBackfill(unittest.TestCase):
    # 6.10.2026: yfinance השמיט יום מסחר שלם (בעוד שהנתונים התוך-יומיים קיימים) - כל המניות
    # סומנו כ"פער" והשינוי היומי התעוות. שחזור מבארים של 5 דקות, רק ליום מלא.
    def _intraday(self, day, n_bars=88, last="17:25"):
        import pandas as pd
        idx = pd.date_range(f"{day} 09:55", periods=n_bars, freq="5min", tz="Asia/Jerusalem")
        if last:
            idx = idx[:-1].append(pd.DatetimeIndex([pd.Timestamp(f"{day} {last}", tz="Asia/Jerusalem")]))
        return __import__("pandas").DataFrame(
            {"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.5, "Volume": 10.0}, index=idx)

    def test_full_day_is_rebuilt(self):
        rows = market_data._intraday_rows_for_holes("X.TA", [dt.date(2026, 10, 6)], self._intraday("2026-10-06"), None)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1]["Close"], 100.5)
        self.assertEqual(rows[0][1]["Volume"], 880.0)

    def test_incomplete_day_is_not_invented(self):
        short = self._intraday("2026-10-06", n_bars=10, last="10:45")
        self.assertEqual(market_data._intraday_rows_for_holes("X.TA", [dt.date(2026, 10, 6)], short, None), [])
        early_end = self._intraday("2026-10-06", n_bars=30, last="12:30")
        self.assertEqual(market_data._intraday_rows_for_holes("X.TA", [dt.date(2026, 10, 6)], early_end, None), [])


class EntrySignal(unittest.TestCase):
    # 7.10.2026: כרטיס ניקוד רב-גורמי לאופק החזקה של עד 3 ימים
    def setUp(self):
        from src import strategy
        self.f = strategy.entry_signal
        self.s = strategy

    def test_israel_strong_setup_is_buy(self):
        sig, why = self.f("TA35", -5.0, None, -12, "Utilities", 10)
        self.assertEqual(sig, self.s.SIGNAL_BUY)
        self.assertIn("ניקוד 6", why)

    def test_israel_drop_alone_is_not_enough(self):
        # ירידה חדה בסקטור חלש וקרוב לממוצע - לא מספיק
        self.assertNotEqual(self.f("TA125", -4.6, None, 3, "Real Estate", 14)[0], self.s.SIGNAL_BUY)

    def test_israel_small_drop_weak_sector_is_avoid(self):
        self.assertEqual(self.f("TA125", -3.8, None, 3, "Real Estate", 15)[0], self.s.SIGNAL_AVOID)

    def test_israel_mid_score_is_wait(self):
        self.assertEqual(self.f("TA125", -3.8, None, None, "Technology", 11)[0], self.s.SIGNAL_WAIT)  # 2+1

    def test_us_uses_recovery_not_hour(self):
        self.assertEqual(self.f("SP500", -6.5, 15, -11, "Technology", None)[0], self.s.SIGNAL_BUY)
        self.assertEqual(self.f("SP500", -3.7, 0, 5, "Energy", None)[0], self.s.SIGNAL_AVOID)

    def test_missing_drop_is_unknown_and_missing_factors_dont_crash(self):
        self.assertEqual(self.f("TA35", float("nan"))[0], self.s.SIGNAL_UNKNOWN)
        self.assertEqual(self.f("TA35", -4.6)[0], self.s.SIGNAL_WAIT)  # רק ירידה חדה = 2 נקודות

    def test_target_is_five_percent(self):
        self.assertAlmostEqual(self.s.FIXED_TARGET_PCT, 0.05)


class StrategySelector(unittest.TestCase):
    """בורר אסטרטגיה (14.10.2026): בלי המתג strategy_selector - בדיוק המצב שלפני השינוי; חזרה מיידית ע"י כיבוי המתג."""

    def setUp(self):
        import src.strategy as s
        self.s = s
        self.addCleanup(s.configure, None)

    def test_defaults_equal_previous_behavior(self):
        self.s.configure(None)
        self.assertEqual((self.s.buy_min_score(), self.s.wait_min_score()), (4, 2))
        self.assertAlmostEqual(self.s.target_frac(), 0.05)
        self.assertEqual(self.s.risk_mult(), 1.0)
        self.assertAlmostEqual(self.s.live_target_price(100.0, 90.0, None), 105.0)

    def test_switch_off_ignores_selection(self):
        self.s.configure({"strategy_selector": False, "strategy_card": "strict", "risk_level": "aggressive"})
        self.assertEqual((self.s.active_card_key(), self.s.active_risk_key()), ("balanced", "conservative"))
        self.assertAlmostEqual(self.s.target_frac(), 0.05)

    def test_switch_on_applies_selection(self):
        self.s.configure({"strategy_selector": True, "strategy_card": "strict", "risk_level": "aggressive"})
        self.assertEqual(self.s.buy_min_score(), 5)
        self.assertAlmostEqual(self.s.target_frac(), 0.07)
        self.assertAlmostEqual(self.s.live_target_price(100.0, 90.0, None), 107.0)
        # אותו ניקוד (4) - מחמירה לא מסווגת אותו כ-לקנות
        sig = self.s.entry_signal("TA35", -4.6, None, None, "Technology", 15)[0]
        self.assertEqual(sig, self.s.SIGNAL_WAIT)
        self.s.configure({"strategy_selector": True, "strategy_card": "balanced", "risk_level": "aggressive"})
        self.assertEqual(self.s.entry_signal("TA35", -4.6, None, None, "Technology", 15)[0], self.s.SIGNAL_BUY)

    def test_unknown_values_fall_back_to_defaults(self):
        self.s.configure({"strategy_selector": True, "strategy_card": "nope", "risk_level": "nope"})
        self.assertEqual((self.s.active_card_key(), self.s.active_risk_key()), ("balanced", "conservative"))


class TrailingNanClose(unittest.TestCase):
    # 8.10.2026: yfinance החזירה שורה ליום המסחר האחרון (7.10) עם Close=NaN - הכרטיס הציג את 6.10.
    def test_last_finished_day_with_nan_close_is_a_hole(self):
        import pandas as pd
        idx = pd.DatetimeIndex(["2026-10-01", "2026-10-05", "2026-10-06", "2026-10-07"], tz="Asia/Jerusalem")
        frame = pd.DataFrame({"Close": [100.0, 101.0, 102.0, float("nan")], "Volume": [1, 1, 1, 1]}, index=idx)
        multi = pd.concat({"X.TA": frame}, axis=1)  # _find_hole_days מצפה לעמודות (טיקר, שדה)
        # "היום" קבוע ל-8.10.2026 - הפונקציה מסתכלת על חלון ימים אחורה מהיום, ובלי הקפאה הבדיקה נכשלת ככל שהזמן עובר
        from unittest import mock

        class _FixedDate(dt.date):
            @classmethod
            def today(cls):
                return dt.date(2026, 10, 8)

        fixed_dt = mock.Mock(wraps=dt)
        fixed_dt.date = _FixedDate
        with mock.patch.object(market_data, "dt", fixed_dt),                 mock.patch.object(market_data, "_latest_completed_day", return_value=dt.date(2026, 10, 7)):
            holes = market_data._find_hole_days(multi, ["X.TA"])
        self.assertIn(dt.date(2026, 10, 7), holes.get("X.TA", []))


class StopCap(unittest.TestCase):
    # 8.10.2026: סטופ ATR (כ-11%) כמעט לא נפגע באופק של 3 ימים - תקרה של 7% מתחת לכניסה
    def test_volatile_stock_stop_is_capped_at_seven_percent(self):
        from src import strategy
        idea = strategy.suggest_strategy(last_close=100.0, last_low=97.0, recent_20d_low=95.0,
                                         overreaction_score=40, atr=6.0)
        self.assertAlmostEqual(idea.stop_loss / idea.entry_limit - 1, -0.07, places=3)

    def test_stable_stock_keeps_its_tighter_atr_stop(self):
        from src import strategy
        idea = strategy.suggest_strategy(last_close=100.0, last_low=97.0, recent_20d_low=95.0,
                                         overreaction_score=40, atr=1.5)
        self.assertGreater(idea.stop_loss / idea.entry_limit - 1, -0.07)


class AlertFeatures(unittest.TestCase):
    # 8.10.2026: וקטורים מועמדים נשמרים לניתוח עתידי, בלי להשפיע על הניקוד
    def _row(self, n=40):
        import pandas as pd
        idx = pd.date_range("2026-08-01", periods=n, freq="B")
        close = pd.Series([100.0 + i * 0.1 for i in range(n)], index=idx)
        close.iloc[-2] = close.iloc[-3] - 3          # יום ירידה לפני ההתראה
        return {"history": close, "highs": close + 1, "lows_series": close - 1, "pct_change": -5.0,
                "last_close": float(close.iloc[-1]), "last_open": float(close.iloc[-2]) * 0.99, "avg_volume_20d": 1000.0}

    def test_compute_returns_all_fields_from_prior_days_only(self):
        from src import alert_features
        f = alert_features.compute(self._row())
        for k in ("dd_5d", "atr_norm_drop", "dollar_vol", "gap_open_pct", "down_streak", "ret_20d", "atr_pct"):
            self.assertIsNotNone(f[k], k)
        self.assertLess(f["dd_5d"], 0)
        self.assertGreaterEqual(f["down_streak"], 1)

    def test_compute_never_raises_on_bad_row(self):
        from src import alert_features
        f = alert_features.compute({})
        self.assertTrue(all(v is None for v in f.values()))

    def test_save_roundtrip(self):
        from src import alert_features
        conn = store.get_conn(os.path.join(tempfile.mkdtemp(), "t.db"))
        alert_features.save(conn, 7, alert_features.compute(self._row()))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM alert_features WHERE alert_id=7").fetchone()[0], 1)


class StrategyStats(unittest.TestCase):
    # 8.10.2026: סטטיסטיקות ברמת יום (cluster bootstrap), נטו אחרי עמלות, ו-Top-K
    FEES = {"IL": {"commission_pct": 0.3, "commission_min": 26.0, "currency": "ILS",
                   "capital_gains_tax_pct": 25.0, "management_fee_annual_pct": 1.15}}

    def _df(self):
        import pandas as pd
        rows = []
        for d, day in enumerate(["2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07"] * 4):
            rows.append({"scan_date": day, "score": 5 if d % 2 == 0 else 0, "y": 1 if d % 2 == 0 else 0,
                         "ret": 3.0 if d % 2 == 0 else -1.0, "pct_change": -4.0 - (d % 3)})
        return pd.DataFrame(rows)

    def test_small_position_pays_minimum_commission(self):
        from src import strategy_stats
        small = strategy_stats.net_return_pct(0.0, 5000, self.FEES)
        large = strategy_stats.net_return_pct(0.0, 20000, self.FEES)
        self.assertLess(small, large)          # מינימום עמלה (26 ש"ח לצד) כבד יותר בפוזיציה קטנה
        self.assertLess(small, -0.9)

    def test_bucket_summary_has_confidence_intervals(self):
        from src import strategy_stats
        t = strategy_stats.bucket_summary(self._df(), self.FEES, position=10000, B=100)
        buy = t[t["קבוצה"].str.startswith("4+")].iloc[0]
        self.assertEqual(buy["התראות"], 10)
        self.assertLessEqual(buy["הצלחה CI"][0], buy["הצלחה %"])
        self.assertGreaterEqual(buy["הצלחה CI"][1], buy["הצלחה %"])

    def test_topk_only_counts_buy_scores_in_filtered_columns(self):
        from src import strategy_stats
        t = strategy_stats.topk_table(self._df(), ks=(1,))
        self.assertEqual(int(t.iloc[0]["K"]), 1)
        self.assertGreaterEqual(t.iloc[0]["רק 4+: הצלחה %"], 99)   # בדוגמה כל ה-4+ הצליחו


class HoldLimitAlert(unittest.TestCase):
    # 13.10.2026: התראה חד-פעמית כשאחזקה עוברת 3 ימי מסחר
    def test_trading_days_held_skips_weekend(self):
        import datetime as dt
        from src import scanner
        # רביעי 7.10.2026: 7, 8 (חמישי), 9 (שישי מקוצר), [10-11 סוף שבוע], 12 (שני)
        n = scanner.trading_days_held("2026-10-07T10:00:00", "IL", dt.date(2026, 10, 8))
        self.assertEqual(n, 2)
        n = scanner.trading_days_held("2026-10-07T10:00:00", "IL", dt.date(2026, 10, 9))
        self.assertEqual(n, 3)
        n = scanner.trading_days_held("2026-10-07T10:00:00", "IL", dt.date(2026, 10, 12))
        self.assertEqual(n, 4)       # הסוף שבוע לא נספר

    def _run(self, bought_at, manual=0, sent=0, today=None):
        import datetime as dt
        from unittest import mock
        from src import scanner, notifier, store
        h = {"id": 1, "ticker": "X.TA", "index_name": "TA35", "bought_at": bought_at,
             "is_manual_trade": manual, "hold_alert_sent": sent}
        fake_today = today or dt.date(2026, 10, 13)
        with mock.patch.object(scanner, "israel_today", return_value=fake_today), \
             mock.patch.object(notifier, "notify_typed") as nt, \
             mock.patch.object(store, "update_hold_alert") as upd:
            scanner._check_hold_limit({}, None, h, "חברה", 100.0, 102.0, "ILS")
        return nt, upd

    def test_sends_once_after_limit(self):
        nt, upd = self._run("2026-10-07T10:00:00")
        nt.assert_called_once()
        self.assertEqual(nt.call_args[0][1], "holdings_hold_limit")
        upd.assert_called_once()

    def test_not_sent_within_limit(self):
        nt, upd = self._run("2026-10-08T10:00:00", today=__import__("datetime").date(2026, 10, 12))
        nt.assert_not_called()
        upd.assert_not_called()

    def test_skips_manual_and_already_sent(self):
        nt, _ = self._run("2026-10-07T10:00:00", manual=1)
        nt.assert_not_called()
        nt, _ = self._run("2026-10-07T10:00:00", sent=1)
        nt.assert_not_called()


class ForwardTestSummary(unittest.TestCase):
    # 13.10.2026: כרטיס מעקב קדימה - ריק לא קורס, וסופר התראות 🟢 גם בלי תוצאות מדודות עדיין
    def test_empty_db(self):
        from src import forward_test, store
        conn = store.get_conn(":memory:")
        cfg = {"position_size": {"ILS": 5000}, "fees": {"IL": {"commission_pct": 0.3, "commission_min": 26.0, "currency": "ILS",
                "capital_gains_tax_pct": 25.0, "management_fee_annual_pct": 1.15}}}
        s = forward_test.summary(conn, cfg)
        self.assertEqual((s["alerts"], s["resolved"], s["pending"]), (0, 0, 0))
        self.assertNotIn("gross", s)          # מעט נתונים - אין אחוזים

    def test_pending_buy_alert_counted(self):
        from src import forward_test, store
        conn = store.get_conn(":memory:")
        conn.execute(
            "INSERT INTO alerts (scan_date, scan_ts, ticker, index_name, pct_change, last_close, prev_close, sector, "
            "dist_from_ma50_pct, intraday_recovery_pct, reason_text, overreaction_score) "
            "VALUES ('2026-10-12', '2026-10-12T10:30:00+03:00', 'X.TA', 'TA35', -6.0, 100, 106, 'Utilities', -12.0, 0, 'x', 50)"
        )
        conn.commit()
        s = forward_test.summary(conn, {"position_size": {"ILS": 5000}, "fees": {}})
        self.assertEqual((s["alerts"], s["pending"]), (1, 1))


class OwnCloseGapPatch(unittest.TestCase):
    """prev_close_gap: כשיש סגירה עצמאית של יום המסחר שלפני last_close_date - משלימים ממנה את הבסיס להשוואה (28.10.2026)."""

    def setUp(self):
        from src import scanner
        self.scanner = scanner
        self.conn = store.get_conn(os.path.join(tempfile.mkdtemp(), "t.db"))

    def _df(self):
        import pandas as pd
        return pd.DataFrame([{
            "ticker": "LUMI.TA", "last_close": 71.28, "prev_close": 74.76, "pct_change": -4.65,
            "last_close_date": dt.date(2026, 10, 29), "prev_close_date": dt.date(2026, 10, 26), "prev_close_gap": True,
        }])

    def test_gap_filled_from_own_close(self):
        store.record_own_close(self.conn, "LUMI.TA", "2026-10-28", 74.50)
        out = self.scanner._patch_gap_from_own_closes(self.conn, self._df())
        r = out.iloc[0]
        self.assertFalse(bool(r["prev_close_gap"]))
        self.assertAlmostEqual(r["prev_close"], 74.50)
        self.assertAlmostEqual(r["pct_change"], (71.28 / 74.50 - 1) * 100, places=4)

    def test_gap_kept_without_own_close(self):
        out = self.scanner._patch_gap_from_own_closes(self.conn, self._df())
        self.assertTrue(bool(out.iloc[0]["prev_close_gap"]))
        self.assertAlmostEqual(out.iloc[0]["pct_change"], -4.65)


class ShadowLogTodayOnly(unittest.TestCase):
    """יומן אותות הצל: בדקות הראשונות אחרי הפתיחה יאהו מחזיר עוד את הסגירה של אתמול - אסור לרשום אותה כאות של היום (2.12.2026)."""

    def test_only_rows_with_todays_data_are_kept(self):
        import pandas as pd
        from src import scanner
        today = dt.date(2026, 12, 2)
        df = pd.DataFrame([
            {"ticker": "OLD.TA", "pct_change": -4.8, "last_close_date": dt.date(2026, 12, 1)},
            {"ticker": "NEW.TA", "pct_change": -3.5, "last_close_date": today},
            {"ticker": "NAT.TA", "pct_change": -3.5, "last_close_date": None},
        ])
        out = scanner._only_today_data(df, True, today=today)
        self.assertEqual(list(out["ticker"]), ["NEW.TA"])

    def test_empty_and_missing_column_untouched(self):
        import pandas as pd
        from src import scanner
        empty = pd.DataFrame(columns=["ticker", "pct_change"])
        self.assertTrue(scanner._only_today_data(empty, True).empty)
        nocol = pd.DataFrame([{"ticker": "X.TA", "pct_change": -4.0}])
        self.assertEqual(len(scanner._only_today_data(nocol, True)), 1)


class RemoveRowsOnce(unittest.TestCase):
    """מחיקה חד-פעמית של רשומות שגויות: רק רשומה שעדיין זהה למה שזוהה, ורק פעם אחת."""

    def setUp(self):
        import sqlite3
        self.c = sqlite3.connect(":memory:")
        self.c.execute("CREATE TABLE signal_log (id INTEGER PRIMARY KEY, ticker TEXT, scan_date TEXT, last_close REAL)")
        self.c.executemany("INSERT INTO signal_log VALUES (?,?,?,?)", [(1, "A.TA", "2026-12-02", 10.0), (2, "B.TA", "2026-12-02", 20.0), (3, "C.TA", "2026-12-02", 30.0)])

    def test_deletes_only_matching_rows_and_only_once(self):
        rows = [{"id": 1, "ticker": "A.TA", "scan_date": "2026-12-02", "last_close": 10.0},
                {"id": 2, "ticker": "B.TA", "scan_date": "2026-12-02", "last_close": 99.0}]   # מחיר שונה: לא נמחק
        self.assertEqual(store.remove_rows_once(self.c, "k1", "signal_log", rows), 1)
        self.assertEqual(sorted(r[0] for r in self.c.execute("SELECT id FROM signal_log")), [2, 3])
        self.c.execute("INSERT INTO signal_log VALUES (1, 'A.TA', '2026-12-02', 10.0)")
        self.assertEqual(store.remove_rows_once(self.c, "k1", "signal_log", rows), 0)             # כבר בוצע
        self.assertEqual(self.c.execute("SELECT count(*) FROM signal_log").fetchone()[0], 3)


class UsHolidays(unittest.TestCase):
    """חגי הבורסות בארה"ב: לא יום מסחר, והיום שאחרי חג מצפה לסגירה של היום האחרון שבו באמת היה מסחר (27.11.2026: כל המניות נראו ישנות)."""

    def test_us_closed_days_are_not_trading_days(self):
        from src.market_hours import is_trading_day
        self.assertFalse(is_trading_day("US", dt.date(2026, 11, 26)))   # חג ההודיה
        self.assertFalse(is_trading_day("US", dt.date(2026, 12, 25)))
        self.assertTrue(is_trading_day("US", dt.date(2026, 11, 27)))
        self.assertTrue(is_trading_day("IL", dt.date(2026, 11, 26)))    # בת"א זה יום מסחר רגיל
        self.assertFalse(is_trading_day("IL", dt.date(2026, 10, 27)))   # יום הבחירות

    def test_expected_close_skips_us_holiday(self):
        self.assertEqual(market_data._expected_last_close_date(dt.date(2026, 11, 27), "AAPL"), dt.date(2026, 11, 25))
        self.assertEqual(market_data._expected_last_close_date(dt.date(2026, 11, 27), "POLI.TA"), dt.date(2026, 11, 26))
        self.assertFalse(market_data.is_data_stale(dt.date(2026, 11, 25), "AAPL", as_of=dt.date(2026, 11, 27)))


class StaleFirstScanNoAlert(unittest.TestCase):
    """דקות אחרי הפתיחה יאהו עוד מחזיר את הסגירה של אתמול: ירידה של אתמול לא הופכת להתראה של היום (2.12.2026)."""

    def test_yesterdays_drop_is_not_alerted_or_sent(self):
        import pandas as pd
        from src import analysis as analysis_mod, constituents, scanner
        today = dt.date.today()
        yesterday = today - dt.timedelta(days=1)
        row = {"ticker": "OLD.TA", "pct_change": -6.0, "last_close": 10.0, "prev_close": 10.6, "last_close_date": yesterday,
               "prev_close_date": yesterday - dt.timedelta(days=1), "prev_close_gap": False, "thin_print": False,
               "history": pd.Series([10.6, 10.0]), "last_volume": 1000, "avg_volume_20d": 1000}
        df = pd.DataFrame([row])
        conn = store.get_conn(os.path.join(tempfile.mkdtemp(), "t.db"))
        cfg = {"drop_threshold_pct": 3.0, "position_size": {"ILS": 10000}, "fees": {}, "multi_day_enabled": True,
               "multi_day_threshold_pct": 5.0, "multi_day_window_days": 3}
        with mock.patch.object(constituents, "get_constituents", return_value=["OLD.TA"]), \
             mock.patch.object(constituents, "get_il_name_map", return_value={}), \
             mock.patch.object(market_data, "fetch_universe_daily_changes", return_value=df), \
             mock.patch.object(market_data, "is_data_stale", return_value=False), \
             mock.patch.object(scanner, "_record_own_closes_all"), \
             mock.patch.object(scanner, "_patch_gap_from_own_closes", side_effect=lambda c, d: d), \
             mock.patch.object(analysis_mod, "classify_drop") as classify, \
             mock.patch.object(scanner.notifier, "send_telegram") as send:
            out = scanner._scan_one_index(cfg, "TA125", conn)
        self.assertEqual(out, [])
        classify.assert_not_called()
        send.assert_not_called()
        self.assertEqual(conn.execute("SELECT count(*) FROM alerts").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT count(*) FROM drop_candidates").fetchone()[0], 0)   # גם לא אזור אזהרה


class PersonalAtrTarget(unittest.TestCase):
    """יעד אישי לכל מניה (2.12.2026): 0.75 x ATR14% בגבולות 3%-12%; בלי ATR / התראות ישנות / רמת סיכון ידנית - היעד הקבוע."""

    def setUp(self):
        import src.strategy as s
        self.s = s
        self.addCleanup(s.configure, None)
        s.configure(None)

    def test_scaled_and_clamped(self):
        self.assertAlmostEqual(self.s.atr_target_pct(8.0), 6.0)
        self.assertAlmostEqual(self.s.atr_target_pct(2.0), 3.0)     # רצפה
        self.assertAlmostEqual(self.s.atr_target_pct(40.0), 12.0)   # תקרה

    def test_unknown_atr_falls_back_to_flat(self):
        for bad in (None, float("nan"), 0, -3, "x", float("inf")):
            self.assertIsNone(self.s.atr_target_pct(bad))
        idea = self.s.suggest_strategy(100.0, 97.0, 95.0, 60, atr=2.0, atr_pct=None)
        self.assertAlmostEqual(idea.target_pct, 5.0)
        self.assertAlmostEqual(idea.target_base, 105.0)

    def test_suggest_strategy_stores_personal_target(self):
        idea = self.s.suggest_strategy(100.0, 97.0, 95.0, 60, atr=2.0, atr_pct=8.0)
        self.assertAlmostEqual(idea.target_pct, 6.0)
        self.assertAlmostEqual(idea.target_base, 106.0)

    def test_manual_risk_level_beats_atr(self):
        self.s.configure({"strategy_selector": True, "risk_level": "aggressive"})
        self.assertIsNone(self.s.atr_target_pct(8.0))
        self.assertAlmostEqual(self.s.suggest_strategy(100.0, 97.0, 95.0, 60, atr=2.0, atr_pct=8.0).target_pct, 7.0)

    def test_live_target_uses_stored_pct_or_flat(self):
        self.assertAlmostEqual(self.s.live_target_price(100.0, 90.0, None, 6.0), 106.0)
        self.assertAlmostEqual(self.s.live_target_price(100.0, 90.0, None, None), 105.0)
        self.assertAlmostEqual(self.s.live_target_price(100.0, 90.0, None, float("nan")), 105.0)
        self.assertAlmostEqual(self.s.alert_target_frac(0), 0.05)

    def test_only_from_cutover_date(self):
        from src import scanner
        row = {"history": None}
        self.assertIsNone(scanner._atr_pct_for_target(row, "2026-12-02"))   # לפני התאריך: בלי חישוב בכלל

class PostAlertPerRowTarget(unittest.TestCase):
    """evaluate מקבל גם יעד לכל שורה (יעד אישי ATR מ-3.12.2026): שורה עם יעד 8% לא נחשבת הצלחה על עלייה של 6%."""

    def test_series_target(self):
        import pandas as pd
        from src import post_alert
        df = pd.DataFrame({"last_close": [100.0, 100.0], "stop_loss": [90.0, 90.0], "entry_limit": [100.0, 100.0],
                           "max_up_3": [6.0, 6.0], "max_dn_3": [-1.0, -1.0], "last_3": [2.0, 2.0]})
        ev = post_alert.evaluate(df, pd.Series([5.0, 8.0]), 3)
        self.assertEqual(list(ev["outcome"]), ["hit_target", "neither"])
        self.assertEqual(list(ev["ret"]), [5.0, 2.0])



if __name__ == "__main__":
    unittest.main()
