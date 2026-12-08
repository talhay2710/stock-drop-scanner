"""מטמון "הצג ישן, רענן ברקע" (stale-while-revalidate) לקריאות רשת איטיות.

st.cache_data(ttl=60) חוסם את הריצה שפוגשת מטמון שפג: טעינת כל המדדים מ-Yahoo לוקחת עד חצי דקה, וכל לחיצה בדף (שמריצה מחדש
את הפרגמנט) נתקעת עליה או מבטלת אותה ומתחילה מחדש (8.12.2026). כאן: ערך שפג אבל עדיין בגיל סביר מוחזר מיד, וריענון אחד
(בכל פעם) רץ ברקע. רק בטעינה הראשונה, בלי שום ערך, מחכים.
"""
import concurrent.futures
import functools
import logging
import threading
import time

import pandas as pd

logger = logging.getLogger(__name__)
_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="swr")  # בריכה קבועה, לא thread חדש בכל ריענון


def _usable(value) -> bool:
    if value is None:
        return False
    return not (isinstance(value, pd.DataFrame) and value.empty)


def _copy(value):
    return value.copy() if isinstance(value, pd.DataFrame) else value


# המצב נשמר ברמת המודול ולא בתוך הדקורטור: הדשבורד מריץ מחדש את קובץ האפליקציה (והדקורטורים) בכל ריצה של Streamlit,
# ומטמון שנוצר בתוך הדקורטור היה מתאפס בכל לחיצה. המפתח הוא שם הפונקציה.
_STATES: dict = {}


def swr(ttl: float, max_stale: float = 900.0):
    """ttl: אחרי כמה שניות מתחיל ריענון ברקע. max_stale: מעבר לגיל הזה לא מציגים ערך ישן, אלא מחכים לחדש."""
    def deco(fn):
        state = _STATES.setdefault(f"{fn.__module__}.{fn.__qualname__}", {"lock": threading.Lock(), "cache": {}, "inflight": set()})
        lock, cache, inflight = state["lock"], state["cache"], state["inflight"]

        def _refresh(key, args, kwargs):
            try:
                value = fn(*args, **kwargs)
                if _usable(value):
                    with lock:
                        cache[key] = (time.monotonic(), value)
            except Exception as e:  # ריענון ברקע שנכשל משאיר את הערך הישן
                logger.warning("ריענון ברקע נכשל (%s): %s", fn.__name__, e)
            finally:
                with lock:
                    inflight.discard(key)

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            key = (args, tuple(sorted(kwargs.items())))
            with lock:
                hit = cache.get(key)
                age = time.monotonic() - hit[0] if hit else None
                start = bool(hit) and age >= ttl and age < max_stale and key not in inflight
                if start:
                    inflight.add(key)
            if hit and age < max_stale:
                if start:
                    _POOL.submit(_refresh, key, args, kwargs)
                return _copy(hit[1])
            value = fn(*args, **kwargs)
            if _usable(value):
                with lock:
                    cache[key] = (time.monotonic(), value)
            return _copy(value)

        def clear() -> None:
            with lock:
                cache.clear()

        wrapper.clear = clear
        return wrapper
    return deco
