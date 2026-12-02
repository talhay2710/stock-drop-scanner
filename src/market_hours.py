"""בדיקת שעות מסחר לפי המדד (ארה"ב / ישראל).

חשוב: מ-5.1.2026 הבורסה לניירות ערך בתל אביב (TASE) עברה משבוע מסחר
ראשון-חמישי לשבוע מסחר שני-שישי (כמו בשווקים הגלובליים), עם יום שישי מקוצר
שנסגר מוקדם לקראת כניסת השבת. יום ראשון כבר אינו יום מסחר.
מקור: https://www.tase.co.il/en/content/about/tradingdays_change
"""
import csv
import datetime as dt
import os
from zoneinfo import ZoneInfo

from .constituents import INDEX_COUNTRY_CODE

_TASE_CLOSED_CSV = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "tase_closed_days.csv")
_tase_closed_cache: set[dt.date] | None = None
_US_CLOSED_CSV = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "us_closed_days.csv")
_us_closed_cache: set[dt.date] | None = None


def _us_closed_days() -> set[dt.date]:
    """ימי חול שהבורסות בארה"ב (NYSE/Nasdaq) סגורות בהם סגירה מלאה, מ-data/us_closed_days.csv (אומת מול נתוני SPY של 2026).
    בלי זה כל מניה אמריקאית נראתה "ישנה" ביום שאחרי חג אמריקאי (למשל 27.11.2026 אחרי חג ההודיה) והסורק רץ גם בחג עצמו.
    לעדכן אחת לשנה (ימי מסחר מקוצרים לא נכללים)."""
    global _us_closed_cache
    if _us_closed_cache is None:
        days: set[dt.date] = set()
        try:
            with open(_US_CLOSED_CSV, encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    days.add(dt.date.fromisoformat(row["date"]))
        except (OSError, ValueError, KeyError):
            pass  # בלי קובץ - ההתנהגות הישנה, לא קריסה
        _us_closed_cache = days
    return _us_closed_cache


def _tase_closed_days() -> set[dt.date]:
    """ימי חול (שני-שישי) שהבורסה בת"א סגורה בהם סגירה מלאה (חגים/ערבי חג). נטען
    מ-data/tase_closed_days.csv. בלי הרשימה הזו כל מניה נראתה "עם פער" אחרי כל חג
    (הקוד הניח שכל יום חול הוא יום מסחר) - מה שחסם את כל ההתראות היומיות בבוקר
    שאחרי חג (4.10.2026, לפני פתיחת המסחר ב-5.10). הרשימה אומתה מול נתוני
    yfinance בפועל: כל תאריך בה חסר אצל כל 125 מניות ת"א35/125, ו-30.9 (חור זמני
    של yfinance, לא חג) לא נמצא בה. לעדכן אחת לשנה."""
    global _tase_closed_cache
    if _tase_closed_cache is None:
        days: set[dt.date] = set()
        try:
            with open(_TASE_CLOSED_CSV, encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    days.add(dt.date.fromisoformat(row["date"]))
        except (OSError, ValueError, KeyError):
            pass  # בלי קובץ - ההתנהגות הישנה (כל יום חול הוא יום מסחר), לא קריסה
        _tase_closed_cache = days
    return _tase_closed_cache


def is_trading_day(country: str, day: dt.date) -> bool:
    """יום מסחר לפי יום בשבוע + חגי הבורסה (ת"א: data/tase_closed_days.csv, ארה"ב: data/us_closed_days.csv)."""
    if day.isoweekday() not in MARKET_HOURS[country]["weekdays"]:
        return False
    if country == "IL":
        return day not in _tase_closed_days()
    if country == "US":
        return day not in _us_closed_days()
    return True

MARKET_HOURS = {
    "US": {
        "tz": "America/New_York", "open": (9, 30), "close": (16, 0),
        "weekdays": {1, 2, 3, 4, 5}, "close_overrides": {},
    },
    "IL": {
        "tz": "Asia/Jerusalem", "open": (9, 59), "close": (17, 30),
        "weekdays": {1, 2, 3, 4, 5},
        "close_overrides": {5: (14, 0)},  # יום שישי - מסחר מקוצר
    },
}


def israel_now() -> dt.datetime:
    """זמן נוכחי לפי שעון ישראל, לא לפי שעון המערכת שמריץ את הקוד - הסריקה
    בענן (GitHub Actions) רצה על UTC, אז scan_ts שנשמר עם dt.datetime.now()
    רגיל היה מוצג בדשבורד באיחור של 2-3 שעות (בהתאם לשעון קיץ/חורף) לעומת
    השעה האמיתית בישראל (24.8.2026)."""
    return dt.datetime.now(ZoneInfo("Asia/Jerusalem"))


def israel_today() -> dt.date:
    """תאריך 'היום' לפי שעון ישראל, לא לפי שעון המערכת שמריץ את הקוד - כדי
    שהדשבורד המקומי (שעון ישראל) והציבורי/הסריקה (UTC ב-GitHub Actions
    ו-Streamlit Cloud) יתחלפו ל'יום חדש' באותו רגע בדיוק, במקום בפער של
    כמה שעות בלילה (24.8.2026)."""
    return israel_now().date()


def _close_for_weekday(spec: dict, weekday: int) -> tuple[int, int]:
    return spec.get("close_overrides", {}).get(weekday, spec["close"])


def bought_after_close(country: str, bought_at: dt.datetime) -> bool:
    """True אם הקנייה (שעון ישראל, כפי שנשמר) בוצעה אחרי סגירת המסחר של אותו יום באותו שוק - כלומר הסגירה של יום הקנייה קדמה לקנייה."""
    spec = MARKET_HOURS[country]
    local = bought_at.replace(tzinfo=ZoneInfo("Asia/Jerusalem")).astimezone(ZoneInfo(spec["tz"]))
    h, m = _close_for_weekday(spec, local.isoweekday())
    return local.time() >= dt.time(h, m)


def is_market_open(index: str) -> bool:
    country = INDEX_COUNTRY_CODE[index.upper()]
    spec = MARKET_HOURS[country]
    now = dt.datetime.now(ZoneInfo(spec["tz"]))
    if not is_trading_day(country, now.date()):
        return False
    close_hm = _close_for_weekday(spec, now.isoweekday())
    open_t = now.replace(hour=spec["open"][0], minute=spec["open"][1], second=0, microsecond=0)
    close_t = now.replace(hour=close_hm[0], minute=close_hm[1], second=0, microsecond=0)
    return open_t <= now <= close_t


def has_closed_today(country: str) -> bool:
    """True אם יום מסחר היום (country) והשעה הנוכחית כבר עברה את שעת הסגירה של
    היום - להבדיל מ"עוד לא נפתח היום" או מסוף שבוע. משמש את market_data.is_data_stale
    כדי לדעת שברגע שהשוק נסגר, הסגירה המצופה היא של היום עצמו ולא רק של אתמול
    (גילינו בפועל 25-26.8.2026: טאואר הוצג עם שינוי יומי שגוי בסיכום היומי,
    כי נתון שפיגר יום שלם מאחורי לא נתפס בכלל כ"תקוע" בבדיקה הישנה - ר' שם)."""
    spec = MARKET_HOURS[country]
    now = dt.datetime.now(ZoneInfo(spec["tz"]))
    if not is_trading_day(country, now.date()):
        return False
    close_hm = _close_for_weekday(spec, now.isoweekday())
    close_t = now.replace(hour=close_hm[0], minute=close_hm[1], second=0, microsecond=0)
    return now > close_t


def get_market_status(country: str) -> dict:
    """מחזיר תמונת מצב מדויקת של השוק: פתוח/סגור, הזמן המקומי, ומתי האירוע
    הבא (פתיחה/סגירה) יחד עם ספירה לאחור אליו. מתחשב בסגירה מוקדמת בימי שישי בישראל."""
    spec = MARKET_HOURS[country]
    tz = ZoneInfo(spec["tz"])
    now = dt.datetime.now(tz)

    def at(day: dt.date, hm: tuple[int, int]) -> dt.datetime:
        return dt.datetime.combine(day, dt.time(hm[0], hm[1]), tzinfo=tz)

    today_open = at(now.date(), spec["open"])
    today_close = at(now.date(), _close_for_weekday(spec, now.isoweekday()))
    is_trading_day_now = is_trading_day(country, now.date())

    if is_trading_day_now and today_open <= now <= today_close:
        return {"open": True, "now": now, "next_change": today_close, "next_label": "נסגר"}

    if is_trading_day_now and now < today_open:
        next_open = today_open
    else:
        d = now.date()
        for _ in range(8):
            d = d + dt.timedelta(days=1)
            if is_trading_day(country, d):
                next_open = at(d, spec["open"])
                break

    return {"open": False, "now": now, "next_change": next_open, "next_label": "נפתח"}


def format_countdown(target: dt.datetime, now: dt.datetime) -> str:
    delta = target - now
    total_minutes = max(0, int(delta.total_seconds() // 60))
    days, rem_minutes = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rem_minutes, 60)
    if days > 0:
        return f"{days} ימים ו-{hours} שעות"
    if hours > 0:
        return f"{hours} שעות ו-{minutes} דקות"
    return f"{minutes} דקות"
