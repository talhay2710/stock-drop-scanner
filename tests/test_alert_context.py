import re
import unittest

import pandas as pd

from src import alert_context as ac, ui_v3


def _hist():
    rows = []
    def add(i, tk, d, out, score, sector="Technology", idx="TA35", pct=-3.0):
        rows.append({"id": i, "ticker": tk, "scan_date": d, "outcome": out, "score": score, "sector": sector, "index_name": idx, "pct_change": pct})
    add(1, "A.TA", "2026-11-02", "hit_target", 4)
    add(2, "A.TA", "2026-11-09", "hit_stop", 5)
    add(3, "A.TA", "2026-11-16", "neither", 2)
    add(4, "A.TA", "2026-11-23", "pending", 4)
    add(5, "A.TA", "2026-11-30", "hit_target", 1)   # ההתראה הנוכחית
    add(6, "B.TA", "2026-11-23", "hit_target", 4)
    add(7, "C.TA", "2026-11-30", "neither", 3)
    add(8, "D", "2026-11-30", "neither", 3, idx="SP500")  # שוק אחר - לא נספר
    return pd.DataFrame(rows)


class HistoryStats(unittest.TestCase):
    def test_counts_exclude_current_and_later(self):
        h = ac.history_stats(_hist(), "A.TA", 5, "2026-11-30")
        self.assertEqual(h["n"], 4)
        self.assertEqual((h["hit"], h["stop"], h["mid"], h["pending"], h["resolved"]), (1, 1, 1, 1, 3))
        self.assertEqual(h["buy"]["resolved"], 2)   # ציון 4+ שנסגרו: id 1 ו-2
        self.assertEqual(h["buy"]["hit"], 1)
        self.assertEqual(h["last"][0]["date"], "2026-11-23")   # האחרונה ראשונה
        self.assertEqual(h["since"], "2026-11-02")

    def test_first_alert_is_none(self):
        self.assertIsNone(ac.history_stats(_hist(), "A.TA", 1, "2026-11-02"))

    def test_html_numbers_match_data(self):
        h = ac.history_stats(_hist(), "A.TA", 5, "2026-11-30")
        html = ui_v3.history_block("א", h, "3 ימים")
        self.assertIn(f'aria-label="{h["resolved"]} התראות: {h["hit"]} ליעד, {h["mid"]} באמצע, {h["stop"]} בסטופ"', html)
        self.assertEqual(len(re.findall(r"<li>", html)), len(h["last"]))


class SectorCounts(unittest.TestCase):
    def test_same_market_same_day_and_previous_day(self):
        row = {"sector": "Technology", "index_name": "TA35", "scan_date": "2026-11-30"}
        s = ac.sector_counts(_hist(), row)
        self.assertEqual(s["today"], 2)          # A ו-C (D אמריקאית)
        self.assertEqual(s["prev"], 2)           # A ו-B ב-23.11
        self.assertEqual(s["prev_day"], "2026-11-23")


class Ladder(unittest.TestCase):
    def test_positions_follow_values_and_skips_missing(self):
        pts = [("סטופ", 90.0, "90", "stop"), ("כניסה", 100.0, "100", "entry"), ("בהתראה", 103.0, "103", "last"),
               ("נמוך", None, "—", "other"), ("יעד", 110.0, "110", "target")]
        svg = ui_v3.price_ladder(pts, "x")
        xs = [float(m) for m in re.findall(r'<(?:line x1|circle cx)="(\d+)"', svg)[1:]]
        self.assertEqual(xs, sorted(xs))
        self.assertNotIn("נמוך", svg)
        self.assertEqual(ui_v3.price_ladder(pts[:2], "x"), "")


class PriceBlock(unittest.TestCase):
    def test_has_both_drops(self):
        html = ui_v3.price_block(-3.1, -1.2, 1.7, 24.0, -13.2, 48.0, 0.4, "")
        self.assertIn("ירידה בזמן ההתראה", html)
        self.assertIn("-3.1%", html)
        self.assertIn("ירידה נוכחית", html)
        self.assertIn("-1.2%", html)
        self.assertIn("ירידה נוכחית", ui_v3.price_block(-3.1, None, None, None, None, None, None, ""))


class MyTrades(unittest.TestCase):
    CLOSED = [
        {"ticker": "A.TA", "entry_price": 100.0, "exit_price": 105.0, "entry_at": "2026-11-01T10:00", "exit_at": "2026-11-03T10:00", "gross_pnl": 250.0, "currency": "ILS"},
        {"ticker": "A.TA", "entry_price": 100.0, "exit_price": 90.0, "entry_at": "2026-11-10T10:00", "exit_at": "2026-11-12T10:00", "gross_pnl": -500.0, "currency": "ILS"},
        {"ticker": "B.TA", "entry_price": 10.0, "exit_price": 11.0, "entry_at": "2026-11-05T10:00", "exit_at": "2026-11-06T10:00", "gross_pnl": 1.0, "currency": "ILS"},
    ]
    HOLD = [{"ticker": "A.TA", "actual_entry_price": 200.0, "bought_at": "2026-12-01T10:00:00"}]

    def test_only_this_ticker_newest_first_and_open_uses_current_price(self):
        m = ac.my_trades(self.CLOSED, self.HOLD, "A.TA", 210.0)
        self.assertEqual([r["entry"] for r in m["rows"]], ["2026-12-01", "2026-11-10", "2026-11-01"])
        self.assertEqual((m["n"], m["wins"], m["losses"], m["open"]), (3, 1, 1, 1))
        self.assertAlmostEqual(m["rows"][0]["pct"], 5.0)
        self.assertAlmostEqual(m["rows"][1]["pct"], -10.0)

    def test_never_bought(self):
        m = ac.my_trades(self.CLOSED, self.HOLD, "Z.TA")
        self.assertEqual(m["n"], 0)
        self.assertIn("לא קנית את המניה בעבר", ui_v3.history_block("ז", None, "3 ימים", m))

    def test_html_rows_match(self):
        m = ac.my_trades(self.CLOSED, self.HOLD, "A.TA", None)
        html = ui_v3.history_block("א", None, "3 ימים", m)
        self.assertEqual(html.count("קנית ב-"), 3)
        self.assertIn("-10.0%", html)
        self.assertIn("עדיין מוחזקת", html)


class MarketBlock(unittest.TestCase):
    def test_vix_has_help_and_value(self):
        html = ui_v3.market_block(22.4, "שוק עולה ותנודתי", None, None)
        self.assertIn('class="qh"', html)
        self.assertIn("מדד הפחד", html)
        self.assertIn("22.4", html)
        self.assertNotIn("מדד הפחד", ui_v3.market_block(None, "", -1.0, None))

    def test_every_metric_has_help(self):
        sec = {"label": "טכנולוגיה", "today": 2, "prev": 3, "prev_label": "אתמול"}
        self.assertEqual(ui_v3.market_block(22.4, "x", -1.0, sec).count('class="qh"'), 3)
        self.assertEqual(ui_v3.price_block(-3, -1, 1.7, 24.0, -13.0, 48.0, 0.4, "").count('class="qh"'), 3)


class ConfiguredHoldDays(unittest.TestCase):
    def test_default_override_and_clamp(self):
        from src import strategy as st
        self.assertEqual(st.configured_hold_days({}), st.HOLD_MAX_DAYS)
        self.assertEqual(st.configured_hold_days(None), st.HOLD_MAX_DAYS)
        self.assertEqual(st.configured_hold_days({"hold_max_days": 5}), 5)
        self.assertEqual(st.configured_hold_days({"hold_max_days": 99}), 30)
        self.assertEqual(st.configured_hold_days({"hold_max_days": 0}), 1)
        self.assertEqual(st.configured_hold_days({"hold_max_days": "x"}), st.HOLD_MAX_DAYS)


if __name__ == "__main__":
    unittest.main()
