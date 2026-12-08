import threading
import time
import unittest

import pandas as pd

from src.swr import swr


class Swr(unittest.TestCase):
    def test_stale_value_returned_immediately_and_refreshed_in_background(self):
        calls, gate = [], threading.Event()

        @swr(ttl=0.05, max_stale=60)
        def slow(x):
            calls.append(x)
            if len(calls) > 1:
                gate.wait(2)   # הריענון ברקע איטי
            return len(calls)

        self.assertEqual(slow(1), 1)           # קריאה ראשונה: מחכים
        time.sleep(0.08)
        t = time.monotonic()
        self.assertEqual(slow(1), 1)           # פג, אבל מוחזר הישן מיד
        self.assertLess(time.monotonic() - t, 0.5)
        self.assertEqual(slow(1), 1)           # ריענון בדרך - לא מתחיל שני
        gate.set()
        for _ in range(50):
            if len(calls) == 2 and slow(1) == 2:
                break
            time.sleep(0.05)
        self.assertEqual(slow(1), 2)
        self.assertEqual(len(calls), 2)

    def test_too_old_waits_for_fresh(self):
        n = []

        @swr(ttl=0.01, max_stale=0.03)
        def f():
            n.append(1)
            return len(n)

        f()
        time.sleep(0.06)
        self.assertEqual(f(), 2)

    def test_failed_or_empty_refresh_keeps_old_and_dataframe_is_copied(self):
        state = {"i": 0}

        @swr(ttl=0.01, max_stale=60)
        def g():
            state["i"] += 1
            return pd.DataFrame({"a": [1]}) if state["i"] == 1 else pd.DataFrame()

        a = g()
        a["a"] = 99                            # שינוי אצל הקורא לא מזהם את המטמון
        time.sleep(0.03)
        b = g()                                # ישן, ובברקע חוזר ריק
        time.sleep(0.15)
        c = g()
        self.assertEqual(int(b["a"].iloc[0]), 1)
        self.assertEqual(int(c["a"].iloc[0]), 1)

    def test_clear(self):
        n = []

        @swr(ttl=60)
        def h():
            n.append(1)
            return len(n)

        h(); h.clear()
        self.assertEqual(h(), 2)


def _make(counter):
    @swr(ttl=60)
    def shared_fn():
        counter.append(1)
        return len(counter)
    return shared_fn


class Rerun(unittest.TestCase):
    def test_redecorating_same_function_shares_cache(self):
        counter = []
        first = _make(counter)
        first.clear()
        self.assertEqual(first(), 1)
        again = _make(counter)       # Streamlit מריץ מחדש את הקובץ ואת הדקורטור בכל ריצה
        self.assertEqual(again(), 1)
        self.assertEqual(len(counter), 1)


if __name__ == "__main__":
    unittest.main()
