"""אורכסטרציית סריקה - מחבר בין כל המודולים לסבב סריקה אחד."""
import logging
import os
import traceback
import statistics
import datetime as dt
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from . import constituents
from .names import sector_he
from . import market_data
from . import analysis as analysis_mod
from . import strategy as strategy_mod
from . import fees as fees_mod
from . import store as store_mod
from . import notifier
from . import tester_telegram
from . import tester_holdings
from . import tester_scan
from . import alert_features
from .config import db_path
from .market_hours import is_market_open, israel_today, israel_now, has_closed_today

logger = logging.getLogger(__name__)


def run_startup_health_check(cfg: dict) -> None:
    """בדיקת בריאות חד-פעמית בהפעלה - yfinance וטלגרם - כדי שבעיה כמו ה-18.8.2026
    (cache עוגיות שבור של yfinance + DNS לא זמין לטלגרם) תתגלה מיד בלוג בהפעלה,
    לפני שהיא גורמת לתסמינים מבלבלים (נתונים ישנים, הודעות חסרות) שעות אחר כך
    בלי שאף אחד ישים לב לסיבה האמיתית. לא נכשלת/לא חוסמת את ההרצה - רק מתריעה."""
    problems = []

    try:
        test_price = market_data.fetch_current_price("AAPL")
        if test_price is None:
            problems.append("yfinance: לא הצליח לשלוף מחיר לדוגמה (AAPL) אחרי כל הניסיונות")
    except Exception as e:
        problems.append(f"yfinance: שגיאה - {e}")

    tg = cfg.get("telegram", {})
    if tg.get("enabled") and tg.get("bot_token") and "REPLACE_ME" not in tg.get("bot_token", ""):
        try:
            # getMe - endpoint קליל שרק מוודא טוקן+חיבור תקינים, בלי לשלוח הודעה
            resp = requests.get(f"https://api.telegram.org/bot{tg['bot_token']}/getMe", timeout=10)
            if not resp.ok:
                problems.append(f"טלגרם: תגובה לא תקינה ({resp.status_code})")
        except Exception as e:
            problems.append(f"טלגרם: שגיאת חיבור - {e}")

    if not problems:
        logger.info("בדיקת בריאות בהפעלה עברה בהצלחה (yfinance + טלגרם תקינים)")
        return

    logger.warning("בדיקת בריאות בהפעלה נכשלה: %s", " | ".join(problems))
    # מתריעים דרך הערוץ שכן עובד, אם יש כזה - כדי שהבעיה תגיע גם כשלא בודקים לוגים
    if not any(p.startswith("טלגרם") for p in problems):
        notifier.notify_typed(
            cfg, "health_startup", "⚠️ <b>בדיקת בריאות בהפעלה נכשלה</b>\n" + "\n".join(problems),
            "⚠️ בדיקת בריאות בהפעלה נכשלה", " | ".join(problems),
        )


def _check_scan_heartbeat(cfg: dict, conn) -> None:
    """רושם heartbeat (הוכחה שהסריקה בפועל רצה ברגע הזה) ובודק כמה זמן עבר
    מאז ה-heartbeat הקודם. הטריגר האמיתי של הסריקה הוא שירות חיצוני
    (cron-job.org) שקורא ל-workflow_dispatch כל 5 דק' - אם *הוא* מפסיק לעבוד
    בשקט (תקלת חשבון, שינוי ב-API וכו'), שום דבר בתוך הסריקה עצמה לא יכול
    להתריע על כך, כי הסריקה פשוט לא רצה. הפתרון: להסתמך על הגיבוי האיטי
    שכבר קיים - ה-schedule המובנה של GitHub (לא אמין, פערים של שעה-שעתיים,
    ר' scan.yml) - שבזמן שהוא כן מפעיל את הסריקה, יכול לזהות בדיעבד שהיה
    פער חריג מאז הריצה הקודמת ולהתריע. לא בודק 'האם עצרנו עכשיו' (בלתי
    אפשרי מבפנים) - רק 'האם היינו שקטים יותר מדי בפרק הזמן שכבר עבר', ומתריע
    פעם אחת בלבד לכל פער (כי כל ריצה מאפסת את נקודת הייחוס להשוואה הבאה)."""
    prev_ts = store_mod.get_last_heartbeat(conn)
    now = dt.datetime.now()
    store_mod.record_heartbeat(conn, now.isoformat(timespec="seconds"))

    if prev_ts is None:
        return
    try:
        prev_dt = dt.datetime.fromisoformat(prev_ts)
    except Exception:
        return

    gap_minutes = (now - prev_dt).total_seconds() / 60
    threshold = abs(cfg.get("scan_heartbeat_gap_alert_minutes", 30))
    if gap_minutes > threshold:
        notifier.notify_typed(
            cfg, "health_heartbeat", (
                f"🔴 <b>הסריקה האוטומטית הייתה שקטה כ-{gap_minutes:.0f} דקות</b>\n"
                "יכול להיות שהטריגר החיצוני (cron-job.org) הפסיק לעבוד באותה תקופה, "
                "או תקלה ב-GitHub Actions. כדאי לבדוק."
            ),
            f"🔴 הסריקה הייתה שקטה כ-{gap_minutes:.0f} דקות", "יכול להיות תקלה ב-cron-job.org/GitHub Actions",
        )
        logger.warning("פער heartbeat חריג: %.1f דקות מאז הסריקה הקודמת", gap_minutes)


def run_scan(cfg: dict) -> list[dict]:
    """מריץ סבב סריקה עבור כל המדדים שהוגדרו ב-cfg['indices'], כל אחד בבדיקת
    שעות המסחר שלו בנפרד (למשל אפשר לסרוק TA35 בזמן שהשוק האמריקאי סגור)."""
    indices = cfg.get("indices") or ([cfg["index"]] if "index" in cfg else [])
    if not indices:
        raise ValueError("לא הוגדר אף מדד ב-config.yaml (indices)")
    strategy_mod.configure(cfg)  # בורר אסטרטגיה (כרטיס ניקוד + רמת סיכון); בלי strategy_selector: ברירות מחדל = המצב הקודם
    try:
        tester_telegram.poll_links(cfg)  # חיבורי טלגרם חדשים של בודקים (לא זורק; no-op בלי USERS_REPO_TOKEN)
    except Exception:
        logger.exception("עדכון חיבורי טלגרם של בודקים נכשל")

    conn = store_mod.get_conn(db_path(cfg))
    _cleanup_stale_shadow_signals(conn)
    _drop_legacy_owner_data(conn)
    try:
        _check_scan_heartbeat(cfg, conn)
    except Exception:
        logger.exception("שגיאה בבדיקת heartbeat הסריקה")
    vix_level, _ = market_data.fetch_vix_level()
    try:
        holdings_value_by_ccy = compute_holdings_value_by_currency(conn)
    except Exception:
        logger.exception("שגיאה בחישוב שווי האחזקות (לצורך גודל פוזיציה מבוסס-סיכון)")
        holdings_value_by_ccy = {}
    all_results = []
    any_open = False
    # בודקים מחוברים: אותם נתוני שוק (נשלפים פעם אחת), אבל זיהוי נפרד לפי הסף והמדדים של כל בודק (tester_scan). מדד שרק בודק בחר
    # נסרק בשבילו בלבד: לא נרשם במסד שלך ולא שולח לך כלום.
    tester_plan = tester_scan.build_plan(cfg)
    owner_indices = [i.upper() for i in indices]
    scan_list = [(i, True) for i in owner_indices]
    if tester_plan:
        scan_list += [(i, False) for i in sorted(tester_plan.indices()) if i not in owner_indices and i in constituents.INDEX_COUNTRY_CODE]
    try:
        for index, owner_active in scan_list:
            if not is_market_open(index):
                logger.info("מחוץ לשעות המסחר של מדד %s - דילוג", index)
                continue
            any_open = True
            try:
                all_results.extend(_scan_one_index(cfg, index, conn, vix_level, holdings_value_by_ccy,
                                                   tester_plan=tester_plan, owner_active=owner_active))
            except Exception as scan_err:
                logger.exception("שגיאה בסריקת מדד %s", index)
                _record_diag(conn, index, "exception", f"{type(scan_err).__name__}: {scan_err} | {traceback.format_exc()[-1100:]}")
        try:
            tester_scan.save_all(tester_plan)
        except Exception:
            logger.exception("שמירת מצב הזיהוי של הבודקים נכשלה")
        if not any_open and israel_now().minute < 5:
            _probe_data_source(conn)  # אבחון: האם הענן מקבל נתונים מיאהו גם כשהשווקים סגורים (שעה אחת בכל פעם)
        try:
            store_mod.sync_holding_state(conn)  # פריסת split: מצב ההתראות מתיישר מול האחזקות לפני הבדיקות (ב-legacy: no-op)
        except Exception:
            logger.exception("שגיאה בסנכרון מצב התראות האחזקה")
        try:
            check_holdings_gains(cfg, conn)
        except Exception:
            logger.exception("שגיאה בבדיקת עליות באחזקות")
        try:
            check_price_alerts(cfg, conn)
        except Exception:
            logger.exception("שגיאה בבדיקת התראות מחיר ידניות")
        try:
            tester_holdings.check_testers(cfg, conn)  # אחזקות של בודקים מחוברים (קוד נפרד; לא נוגע בהתראות שלך)
        except Exception:
            logger.exception("שגיאה בבדיקת אחזקות של בודקים")
        try:
            check_reversal_confirmations(cfg, conn)
        except Exception:
            logger.exception("שגיאה בבדיקת אישור היפוך")
    finally:
        conn.close()
    return all_results


def _drop_legacy_owner_data(conn) -> None:
    """חד-פעמי (3.12.2026, שלב 7 בפיצול ה-DB): מוחק מ-alerts.db את עמודות/טבלאות נתוני המשתמש הישנות (הנתונים החיים ב-user.db).
    רץ רק בענן (הסורק הוא הכותב היחיד של alerts.db). לא זורק - כשל משאיר את המסד כמות שהוא והסריקה ממשיכה."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    try:
        res = store_mod.drop_legacy_owner_data_once(conn)
        if res:
            logger.info("שלב 7 של פיצול ה-DB: %s", res)
    except Exception:
        logger.exception("הסרת נתוני המשתמש הישנים מ-alerts.db נכשלה (לא משפיע על הסריקה)")


def _cleanup_stale_shadow_signals(conn) -> None:
    """חד-פעמי (2.12.2026): מסיר מיומן אותות הצל רשומות שנרשמו עם הנתון של אתמול כאילו היה של היום. רץ רק בענן (הסורק הוא
    הכותב היחיד של המסד); הרשומות המלאות שנמחקו נשמרות בקובץ ב-data/. לא זורק."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    try:
        import json
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "signal_log_stale_removed_2026-12-02.json")
        if not os.path.exists(path):
            return
        with open(path, encoding="utf-8") as f:
            rows = json.load(f)["rows"]
        n = store_mod.remove_rows_once(conn, "signal_log_stale_2026-12-02", "signal_log", rows)
        if n:
            logger.info("הוסרו %d רשומות ישנות-שגויות מיומן אותות הצל", n)
    except Exception:
        logger.exception("ניקוי יומן אותות הצל נכשל (לא משפיע על הסריקה)")


def _gain_level(gain_pct: float, start_pct: float, step_pct: float) -> int | None:
    """רמת המדרגה הנוכחית (0, 1, 2...) שהעלייה כבר חצתה - None אם עוד לא הגיעה
    לסף ההתחלתי. למשל עם start=2, step=1: 2.3%->0, 3.9%->1, 5.0%->2 וכו'."""
    if gain_pct < start_pct:
        return None
    return int((gain_pct - start_pct) // step_pct)


def compute_holdings_value_by_currency(conn, price_fetcher=None) -> dict[str, float]:
    """שווי שוק נוכחי של כל האחזקות הפתוחות (bought=1), לפי מטבע - לתצוגה
    בלבד ("שווי התיק הכולל" בדשבורד, ליד שדה "גודל התיק הכולל" הידני). מחושב
    תמיד מחדש מהמחירים החיים, לא נשמר ב-config. price_fetcher אופציונלי -
    הדשבורד מעביר את הגרסה שלו עם cache (st.cache_data)."""
    price_fetcher = price_fetcher or market_data.fetch_current_price
    holdings = store_mod.get_bought_holdings(conn)
    if not holdings:
        return {}
    tickers = list({h["ticker"] for h in holdings})
    price_map = {t: price_fetcher(t) for t in tickers}
    value_by_ccy: dict[str, float] = {}
    for h in holdings:
        price = price_map.get(h["ticker"])
        qty = h["actual_qty"]
        if price is None or not qty:
            continue
        ccy = constituents.INDEX_CURRENCY.get(h.get("index_name"), "ILS")
        value_by_ccy[ccy] = value_by_ccy.get(ccy, 0.0) + price * qty
    return value_by_ccy


def check_holdings_gains(cfg: dict, conn) -> None:
    """בודק את כל האחזקות שסומנו כ'נקנו בפועל' - אם מניה עלתה מספיק מעל מחיר
    הכניסה האמיתי שלך, שולח התראת טלגרם עם רווח נטו אמיתי. מתריע פעם אחת לכל
    מדרגת עלייה (start_pct, ואז כל step_pct נוספים) - לא מציף על כל בדיקה."""
    start_pct = abs(cfg.get("holdings_gain_alert_start_pct", 2.0))
    step_pct = abs(cfg.get("holdings_gain_alert_step_pct", 1.0)) or 1.0
    holdings = store_mod.get_bought_holdings(conn)
    if not holdings:
        return

    tickers = list({h["ticker"] for h in holdings})
    # מחיר עדכני אמיתי לכל טיקר בנפרד (regularMarketPrice) - לא ההורדה בבת אחת
    # (fetch_universe_daily_changes), שהתבררה כמפגרת לפעמים אחרי סשן המסחר האחרון.
    # מספר האחזקות קטן, אז קריאה בודדת לכל טיקר לא מכבידה
    price_map = {t: market_data.fetch_current_price(t) for t in tickers}
    # רק לגיבוי - תאריך הסגירה היומית (ההורדה בבת אחת), למקרה ש-regularMarketPrice
    # עצמו יהיה איכשהו ישן יותר מהכניסה שלך
    price_df = market_data.fetch_universe_daily_changes(tickers)
    close_date_map = dict(zip(price_df["ticker"], price_df["last_close_date"])) if not price_df.empty else {}

    # תופסים סגירה יומית בעצמנו (מהמחיר החי per-ticker, לא תלוי בפער של
    # yfinance ב-fetch_universe_daily_changes - ר' src/store.py:record_own_close,
    # 23.9.2026) בכל סבב סריקה - כאן, לא רק בדשבורד, כי הסריקה רצה כל 5 דקות
    # לפי לו"ז קבוע (cron-job.org) בלי תלות בכך שמישהו פותח את הדשבורד ממש
    # סביב שעת הסגירה. חייב לרוץ *לפני* ה-is_market_open filter למטה (זה
    # מדלג על החזקות כשהשוק סגור - בדיוק כשצריך לתפוס את הסגירה).
    _today_iso_close = israel_today().isoformat()
    for h in holdings:
        _current_for_close = price_map.get(h["ticker"])
        if _current_for_close is None:
            continue
        _country_for_close = constituents.INDEX_COUNTRY_CODE.get(h.get("index_name"), "IL")
        if has_closed_today(_country_for_close):
            store_mod.record_own_close(conn, h["ticker"], _today_iso_close, _current_for_close)

    for h in holdings:
        if h.get("index_name") and not is_market_open(h["index_name"]):
            continue
        current = price_map.get(h["ticker"])
        entry = h["actual_entry_price"]
        qty = h["actual_qty"]
        if current is None or not entry:
            continue

        bought_dt = None
        if h.get("bought_at"):
            try:
                bought_dt = dt.datetime.fromisoformat(h["bought_at"])
            except Exception:
                pass

        close_date = close_date_map.get(h["ticker"])
        if bought_dt is not None and close_date is not None and close_date < bought_dt.date():
            # הסגירה האחרונה שיש לנו היא עוד מלפני שקנית - עדיין אין נתון רלוונטי
            # להשוואה מול מחיר הכניסה שלך (זו לא "עלייה", זו סתם סגירה ישנה)
            continue

        display_name = h["company_name"] or h["ticker"]
        country_code = constituents.INDEX_COUNTRY_CODE.get(h["index_name"], "IL")
        ccy = constituents.INDEX_CURRENCY.get(h["index_name"], "ILS")
        ccy_symbol = CURRENCY_DISPLAY.get(ccy, ccy)

        gain_pct = (current / entry - 1) * 100
        level = _gain_level(gain_pct, start_pct, step_pct)
        last_alerted = h["last_gain_alert_pct"]
        last_level = _gain_level(last_alerted, start_pct, step_pct) if last_alerted is not None else None
        if level is not None and (last_level is None or level > last_level):
            holding_days = max((israel_today() - bought_dt.date()).days, 1) if bought_dt is not None else 1
            net = fees_mod.compute_net_result(
                country_code=country_code, buy_price=entry, sell_price=current,
                position_size_ccy=entry * (qty or 0), holding_days=holding_days, fees_cfg=cfg["fees"],
            )
            message = "\n".join([
                f"📈 <b>{display_name} עלתה {_signed(gain_pct, 1, '%')} מהכניסה שלך</b>",
                f"{h['ticker']}",
                "",
                "💡 <b>מחירים</b>",
                f"כניסה: {_format_price(entry, ccy, with_unit=False)}  |  "
                f"נוכחי: {_format_price(current, ccy, with_unit=False)}",
                f"מספר מניות: {qty:,.0f}",
                "",
                "💰 <b>נטו</b>",
                f"רווח נטו: {_signed(net.net_pnl)} {ccy_symbol}  ({_signed(net.net_return_pct, 1, '%')})",
            ])
            notifier.notify_typed(
                cfg, "holdings_gain", message,
                f"📈 {display_name} עלתה {_signed(gain_pct, 1, '%')}", "מהכניסה שלך",
            )
            store_mod.update_gain_alert(conn, h["id"], gain_pct)

        _check_stop_proximity(cfg, conn, h, display_name, entry, current, ccy)
        _check_target_proximity(cfg, conn, h, display_name, entry, current, ccy)
        _check_hold_limit(cfg, conn, h, display_name, entry, current, ccy)


STOP_LOSS_FACTOR = 0.97  # תואם לחישוב הסטופ באסטרטגיה (strategy.py) - כ-3% מתחת לכניסה
STOP_WARN_PCT = 2.0      # "מתקרב לסטופ" = במרחק הזה (%) או פחות מעל קו הסטופ
TARGET_WARN_PCT = 2.0    # "מתקרב ליעד" = במרחק הזה (%) או פחות מתחת ליעד


def _check_stop_proximity(cfg: dict, conn, h: dict, display_name: str, entry: float, current: float, ccy: str) -> None:
    """מתריע פעם אחת כשאחזקה מתקרבת (או כבר חצתה) את הסטופ-לוס המשוער שלה -
    3% מתחת למחיר הכניסה בפועל שלך, אותה מוסכמה בדיוק כמו בהצעת האסטרטגיה
    המקורית. לא מציף: מתריע פעם אחת בכניסה לאזור הסכנה, ומתאפס בשקט (בלי
    הודעה) רק כשהמחיר מתרחק בבירור בחזרה למעלה."""
    warn_pct = abs(cfg.get("holdings_stop_warn_pct", STOP_WARN_PCT))
    stop_price = h.get("holding_stop_price") or (entry * STOP_LOSS_FACTOR)
    distance_pct = strategy_mod.stop_distance_pct(current, stop_price)
    was_active = bool(h.get("stop_alert_active"))

    if distance_pct > warn_pct:
        if was_active and distance_pct > warn_pct * 2:
            store_mod.update_stop_alert(conn, h["id"], False)
        return
    if was_active:
        return

    title = (
        f"🛑 <b>{display_name} חצתה את הסטופ שלך</b>" if current <= stop_price
        else f"🛑 <b>{display_name} מתקרבת לסטופ שלך</b>"
    )
    message = "\n".join([
        title,
        f"{h['ticker']}",
        "",
        f"מחיר נוכחי: {_format_price(current, ccy, with_unit=False)}",
        f"<b>הסטופ שלך: {_format_price(stop_price, ccy, with_unit=False)}</b>",
        f"נכנסת ב-{_format_price(entry, ccy, with_unit=False)}",
    ])
    desktop_title = (
        f"🛑 {display_name} חצתה את הסטופ שלך" if current <= stop_price
        else f"🛑 {display_name} מתקרבת לסטופ שלך"
    )
    notifier.notify_typed(cfg, "holdings_stop", message, desktop_title, f"מחיר נוכחי: {_format_price(current, ccy, with_unit=False)}")
    store_mod.update_stop_alert(conn, h["id"], True)


def trading_days_held(bought_at, country_code: str, today: dt.date | None = None) -> int:
    """ימי מסחר מיום הקנייה עד היום (כולל שניהם) - אותו חישוב כמו _trading_days_held בדשבורד."""
    from .market_hours import is_trading_day
    try:
        day = dt.date.fromisoformat(str(bought_at)[:10])
    except Exception:
        return 1
    today = today or israel_today()
    n = 0
    while day <= today:
        if is_trading_day(country_code, day):
            n += 1
        day += dt.timedelta(days=1)
    return max(n, 1)


def _check_hold_limit(cfg: dict, conn, h: dict, display_name: str, entry: float, current: float, ccy: str) -> None:
    """מתריע פעם אחת כשאחזקה עוברת את אופק האסטרטגיה (HOLD_MAX_DAYS ימי מסחר) - האסטרטגיה נבדקה על החזקה
    של עד 3 ימים, אז אחזקה שנשארה מעבר לזה כבר לא "לפי האסטרטגיה" וכדאי לשקול אותה מחדש (13.10.2026).
    אחזקה ידנית (is_manual_trade) לא נכללת - היא לא נכנסה לפי אות האסטרטגיה מלכתחילה."""
    if h.get("hold_alert_sent") or h.get("is_manual_trade") or not h.get("bought_at"):
        return
    country = constituents.INDEX_COUNTRY_CODE.get(h.get("index_name"), "IL")
    days = trading_days_held(h["bought_at"], country)
    hold_days = strategy_mod.configured_hold_days(cfg)
    if days <= hold_days:
        return

    pnl_pct = (current / entry - 1) * 100
    message = "\n".join([
        f"⏰ <b>{display_name} מוחזקת {days} ימי מסחר</b>",
        f"{h['ticker']}",
        "",
        f"האסטרטגיה נבדקה על החזקה של עד {hold_days} ימי מסחר.",
        f"מחיר נוכחי: {_format_price(current, ccy, with_unit=False)} ({_signed(pnl_pct, 1, '%')} מהכניסה)",
        f"נכנסת ב-{_format_price(entry, ccy, with_unit=False)}",
    ])
    notifier.notify_typed(
        cfg, "holdings_hold_limit", message,
        f"⏰ {display_name} מוחזקת {days} ימי מסחר", f"{_signed(pnl_pct, 1, '%')} מהכניסה",
    )
    store_mod.update_hold_alert(conn, h["id"], True)


def _check_target_proximity(cfg: dict, conn, h: dict, display_name: str, entry: float, current: float, ccy: str) -> None:
    """אותה לוגיקה בדיוק כמו _check_stop_proximity, בכיוון ההפוך - מתריע פעם
    אחת כשאחזקה מתקרבת (או כבר הגיעה) ליעד המכירה שלה. היעד מחושב דרך
    strategy.live_target_price - אותו מקור אמת בדיוק שהדשבורד משתמש בו
    לתצוגה, כדי ששניהם תמיד יראו את אותו יעד."""
    warn_pct = abs(cfg.get("holdings_target_warn_pct", TARGET_WARN_PCT))
    stop_price = h.get("holding_stop_price") or (entry * STOP_LOSS_FACTOR)
    target_price = strategy_mod.live_target_price(entry, stop_price, h.get("target_base"), h.get("target_pct"))
    distance_pct = strategy_mod.target_distance_pct(current, target_price)
    was_active = bool(h.get("target_alert_active"))

    if distance_pct > warn_pct:
        if was_active and distance_pct > warn_pct * 2:
            store_mod.update_target_alert(conn, h["id"], False)
        return
    if was_active:
        return

    title = (
        f"🎯 <b>{display_name} הגיעה ליעד שלך!</b>" if current >= target_price
        else f"🎯 <b>{display_name} מתקרבת ליעד שלך</b>"
    )
    message = "\n".join([
        title,
        f"{h['ticker']}",
        "",
        f"מחיר נוכחי: {_format_price(current, ccy, with_unit=False)}",
        f"<b>היעד שלך: {_format_price(target_price, ccy, with_unit=False)}</b>",
        f"נכנסת ב-{_format_price(entry, ccy, with_unit=False)}",
    ])
    desktop_title = (
        f"🎯 {display_name} הגיעה ליעד שלך!" if current >= target_price
        else f"🎯 {display_name} מתקרבת ליעד שלך"
    )
    notifier.notify_typed(cfg, "holdings_target", message, desktop_title, f"מחיר נוכחי: {_format_price(current, ccy, with_unit=False)}")
    store_mod.update_target_alert(conn, h["id"], True)


def check_price_alerts(cfg: dict, conn) -> None:
    """בודק את כל התראות המחיר הידניות הפעילות - אם המניה חצתה את מחיר היעד
    בכיוון שביקשת (מעל/מתחת), שולח התראת טלגרם וסוגר את ההתראה (חד-פעמית,
    לא חוזרת על עצמה). זו לא התראת "ירידה חדה" של הסורק - היא פשוט "תגיד לי
    כשמניה X מגיעה למחיר Y", בלי קשר לניתוח תגובת-יתר."""
    alerts = store_mod.get_active_price_alerts(conn)
    if not alerts:
        return

    tickers = list({a["ticker"] for a in alerts})
    price_map = {t: market_data.fetch_current_price(t) for t in tickers}

    for a in alerts:
        current = price_map.get(a["ticker"])
        if current is None:
            continue
        target = a["target_price"]
        crossed = (current >= target) if a["direction"] == "above" else (current <= target)
        if not crossed:
            continue

        display_name = a["company_name"] or a["ticker"]
        ccy = constituents.INDEX_CURRENCY.get(a.get("index_name"), "ILS")
        direction_word = "מעל" if a["direction"] == "above" else "מתחת ל"
        message = "\n".join([
            f"🔔 <b>{display_name} הגיעה ל{direction_word}-{_format_price(target, ccy, with_unit=False)}</b>",
            f"{a['ticker']}",
            "",
            f"מחיר נוכחי: {_format_price(current, ccy, with_unit=False)}",
            f"מחיר יעד שקבעת: {_format_price(target, ccy, with_unit=False)}",
        ])
        notifier.notify_typed(
            cfg, "price_alert", message,
            f"🔔 {display_name} הגיעה ל{direction_word}-{_format_price(target, ccy, with_unit=False)}",
            f"מחיר נוכחי: {_format_price(current, ccy, with_unit=False)}",
        )
        store_mod.deactivate_price_alert(conn, a["id"], triggered=True)
        logger.info("התראת מחיר הופעלה: %s %s %s", a["ticker"], direction_word, target)


def check_reversal_confirmations(cfg: dict, conn) -> None:
    """עוקב אחרי התראות ירידה שנשלחו היום ומחפש סימן היפוך אמיתי - התאוששות של
    reversal_confirm_pct מהשפל שנרשם מאז ההתראה. לא מחליף את התראת הירידה
    המקורית (שממשיכה לצאת מיד, בלי שום עיכוב) - זו התראה נוספת ונפרדת, רק אם
    וכשיש התאוששות בפועל. מפסיק לעקוב ברגע שנשלחה (reversal_alert_sent),
    ומתאפס ממילא מחר (scan_date חדש)."""
    scan_date = israel_today().isoformat()
    pending = store_mod.get_pending_reversal_watches(conn, scan_date)
    if not pending:
        return

    reversal_pct = abs(cfg.get("reversal_confirm_pct", 3.0))
    max_age_hours = abs(cfg.get("reversal_max_age_hours", 4.0))

    for p in pending:
        # קפיצה שמגיעה מאוחר מדי אחרי ההתראה המקורית כבר לא אומרת הרבה עליה -
        # יכול להיות תנודה סתמית של סוף היום, לא המשך ישיר לירידה שהתריעה
        # (ר' ביקורת "Time Decay" ב-project_strategy_gpt_feedback_overhaul).
        # מפסיקים לעקוב בלי לשלוח שום התראה, לא רק מדלגים על הסבב הזה.
        try:
            alerted_at = dt.datetime.fromisoformat(p["scan_ts"])
            now_ref = israel_now() if alerted_at.tzinfo else dt.datetime.now()
            age_hours = (now_ref - alerted_at).total_seconds() / 3600
        except Exception:
            age_hours = 0.0
        if age_hours > max_age_hours:
            store_mod.mark_reversal_expired(conn, p["id"])
            continue

        current = market_data.fetch_current_price(p["ticker"])
        if current is None or current <= 0:
            continue

        prior_low = p.get("reversal_low_price")
        low = min(prior_low, current) if prior_low else current
        if low < (prior_low or low):
            store_mod.update_reversal_low(conn, p["id"], low)

        bounce_pct = (current - low) / low * 100
        if bounce_pct < reversal_pct:
            continue

        ccy = constituents.INDEX_CURRENCY.get(p.get("index_name"), "ILS")
        display_name = p.get("company_name") or p["ticker"]
        alert_time = p["scan_ts"][11:16] if p.get("scan_ts") and len(p["scan_ts"]) >= 16 else ""

        lines = [
            f"🔄 <b>{display_name} מראה סימני התאוששות</b>",
            f"{p['ticker']}",
            "",
            f"הירידה המקורית: {_signed(p['pct_change'], 1, '%')}"
            + (f" (התראה נשלחה ב-{alert_time})" if alert_time else ""),
            f"מחיר נוכחי: {_format_price(current, ccy, with_unit=False)} "
            f"(עלתה {_signed(bounce_pct, 1, '%')} מהשפל של היום)",
        ]
        if p.get("intraday_recovery_pct") is not None:
            lines.append(f"התאוששות תוך-יומית: {p['intraday_recovery_pct']:.0f}%")
        if p.get("entry_limit") and p.get("stop_loss") and p.get("target_base"):
            lines.append("")
            lines.append(
                f"כניסה מוצעת: {_format_price(p['entry_limit'], ccy, with_unit=False)} | "
                f"סטופ: {_format_price(p['stop_loss'], ccy, with_unit=False)} | "
                f"יעד: {_format_price(p['target_base'], ccy, with_unit=False)}"
            )

        notifier.notify_typed(
            cfg, "reversal_alert", "\n".join(lines),
            f"🔄 {display_name} מראה סימני התאוששות", f"עלתה {_signed(bounce_pct, 1, '%')} מהשפל של היום",
        )
        try:
            tester_telegram.broadcast(cfg, "\n".join(lines), kind="reversal", index=p.get("index_name"))
        except Exception:
            logger.exception("שליחת סימני התאוששות לבודקים נכשלה (לא משפיע על ההתראה שלך)")
        store_mod.mark_reversal_alert_sent(conn, p["id"])
        logger.info("התראת היפוך נשלחה: %s (%.1f%% מהשפל)", p["ticker"], bounce_pct)


def _only_today_data(df: pd.DataFrame, is_israeli: bool, today: dt.date | None = None) -> pd.DataFrame:
    """שורות שהנתון האחרון שלהן הוא של היום (בשעון השוק שלהן). נקרא רק כשהשוק פתוח, אז נתון של אתמול = יאהו עוד לא התעדכן."""
    if df.empty or "last_close_date" not in df.columns:
        return df
    if today is None:
        today = dt.datetime.now(ZoneInfo(market_data.MARKET_HOURS["IL" if is_israeli else "US"]["tz"])).date()
    return df[df["last_close_date"].apply(lambda d: d is not None and pd.notna(d) and d >= today)]


def _log_shadow_signals(cfg: dict, conn, df: pd.DataFrame, index: str, is_israeli: bool,
                         name_map: dict, scan_date: str, index_change_pct: float | None,
                         vix_level: float | None, market_regime_tag: str) -> None:
    """שומר את הפרופיל המלא (כל הגורמים הגולמיים + הניקוד) של כל מניה שמראה
    ירידה משמעותית - גם אם היא לא עברה את סף ההתראה בפועל ולא נשלחה עליה שום
    הודעה. לא משפיע על זרימת ההתראות בשום צורה - המטרה היחידה היא שמאגר
    הנתונים לבדיקת האסטרטגיה יגדל הרבה יותר מהר מקצב ההתראות עצמן (ר' ביקורת
    GPT ב-project_strategy_gpt_feedback_overhaul: 60-75 התראות זה מעט מדי).
    סף נמוך יותר מסף ההתראה עצמו (signal_log_threshold_pct), אבל לא כל ירידה
    כלשהי - כדי לא להכביד יתר על המידה על yfinance החינמי."""
    log_threshold = abs(cfg.get("signal_log_threshold_pct", 3.5))
    alert_threshold = abs(cfg["drop_threshold_pct"])
    # טיקר עם prev_close_gap: pct_change פורש כמה ימי מסחר, לא יום - לא נרשם כאות
    # "יומי" (אחרת מאגר האסטרטגיה מתמלא באותות שקריים, 1.10.2026).
    _gapped = df["prev_close_gap"].fillna(False) if "prev_close_gap" in df.columns else False
    _thin_s = df["thin_print"].fillna(False).astype(bool) if "thin_print" in df.columns else False
    candidates = df[(df["pct_change"] <= -log_threshold) & (~_gapped) & (~_thin_s)]
    # בדקות הראשונות אחרי הפתיחה יאהו עדיין מחזיר רק את הסגירה של אתמול: pct_change הוא של אתמול, לא של היום. לא רושמים אותו
    # כאות של היום (2.12.2026: 4 ירידות של אתמול נרשמו ב-10:01 כאילו היו של היום, והרשומה היחידה-ליום חסמה את האמיתית).
    candidates = _only_today_data(candidates, is_israeli)

    for _, row in candidates.iterrows():
        ticker = row["ticker"]
        if store_mod.signal_already_logged(conn, ticker, scan_date):
            continue

        company_name = name_map.get(ticker)
        if not company_name and is_israeli:
            company_name = "מניה ישראלית (שם לא זוהה)"

        volume_ratio = None
        if row.get("last_volume") and row.get("avg_volume_20d"):
            volume_ratio = row["last_volume"] / row["avg_volume_20d"]

        try:
            analysis = analysis_mod.classify_drop(
                ticker=ticker, yahoo_symbol=ticker, company_name=company_name,
                is_israeli=is_israeli, pct_change=row["pct_change"], close_history=row["history"],
                index_change_pct=index_change_pct, cfg=cfg, volume_ratio=volume_ratio,
                vix_level=vix_level, intraday_recovery_pct=row.get("intraday_recovery_pct"),
            )
        except Exception:
            logger.exception("נכשל תיעוד אות-צל עבור %s", ticker)
            continue

        store_mod.log_signal(conn, {
            "scan_date": scan_date,
            "scan_ts": israel_now().isoformat(timespec="seconds"),
            "ticker": ticker,
            "company_name": company_name,
            "index_name": index,
            "pct_change": row["pct_change"],
            "last_close": row["last_close"],
            "was_alerted": 1 if row["pct_change"] <= -alert_threshold else 0,
            "zscore": analysis.zscore,
            "rsi": analysis.rsi,
            "volume_ratio": analysis.volume_ratio,
            "vix_level": analysis.vix_level,
            "intraday_recovery_pct": analysis.intraday_recovery_pct,
            "residual_drop_pct": analysis.residual_drop_pct,
            "dist_from_ma50_pct": analysis.dist_from_ma50_pct,
            "market_regime": market_regime_tag,
            "overreaction_score": analysis.overreaction_score,
            "quality_score": analysis.quality.score if analysis.quality else None,
            "quality_tier": analysis.quality.tier if analysis.quality else None,
            "rebound_tier": analysis.rebound_tier,
        })


def _historical_expected_max_drop_pct(conn) -> float | None:
    """חציון, מתוך כל ההתראות ההיסטוריות עם day_low_price ידוע, של הירידה
    הכוללת מהסגירה הקודמת (prev_close) עד לשפל של אותו יום מסחר - באותו
    בסיס השוואה בדיוק כמו pct_change של ההתראה עצמה (גם הוא נמדד מול
    prev_close), כדי שהמספרים יהיו ניתנים להשוואה ישירה במקום להישמע סותרים
    (ר' תלונת המשתמש 27.8.2026: "3.8% בהתראה מול 0.7% בצפי" - כי הגרסה
    הקודמת מדדה מול מחיר ההתראה עצמו, לא מול prev_close). חציון (לא ממוצע)
    כדי שמקרה קיצון בודד לא יזיז את המספר. גדל עם הזמן ככל שנצברות עוד
    התראות - לא קבוע."""
    rows = conn.execute(
        "SELECT prev_close, day_low_price FROM alerts "
        "WHERE day_low_price IS NOT NULL AND prev_close IS NOT NULL AND prev_close > 0 AND pct_change < 0"
    ).fetchall()
    drops = [max(0.0, (prev_close - day_low) / prev_close * 100.0) for prev_close, day_low in rows]
    if not drops:
        return None
    return statistics.median(drops)


def _probe_data_source(conn) -> None:
    """17.10.2026: בדיקת ניסיון קלה לשליפת ת"א 35 (רק כשכל השווקים סגורים) - מתעדת ב-scan_diag כמה נתונים חזרו."""
    try:
        tickers = constituents.get_constituents("TA35")
        df = market_data.fetch_universe_daily_changes(tickers)
        last = df["last_close_date"].max() if not df.empty else None
        _record_diag(conn, "TA35", "probe", f"rows={len(df)} tickers={len(tickers)} last_close_date={last} last_fetch={market_data.LAST_FETCH_DIAG}")
    except Exception as e:
        _record_diag(conn, "TA35", "probe_error", f"{type(e).__name__}: {e}")


def _record_diag(conn, index: str, stage: str, message: str) -> None:
    try:
        store_mod.record_scan_diag(conn, israel_now().isoformat(timespec="seconds"), index, stage, message)
    except Exception as e:  # אבחון הוא בונוס - לעולם לא מפיל סריקה
        logger.warning("רישום אבחון הסריקה נכשל: %s", e)


def _record_quality(conn, index: str, total: int, stale: int, thin: int) -> None:
    try:
        store_mod.record_scan_quality(conn, israel_today().isoformat(), israel_now().isoformat(timespec="seconds"),
                                      index, total, stale, thin)
    except Exception as e:  # תקציר איכות הנתונים הוא בונוס - לעולם לא מפיל סריקה
        logger.warning("רישום איכות הסריקה נכשל: %s", e)


def _record_own_closes_all(conn, df: pd.DataFrame, country_code: str) -> None:
    """אחרי סגירת המסחר רושמים בעצמנו את הסגירה של *כל* מניה שנסרקת (לא רק אחזקות) - כך שכש-yfinance מדלגת על יום מסחר
    (27.10.2026: אין שורה ל-27.10 לאף מניה בת"א) אפשר להשלים את הבסיס להשוואה מהרישום שלנו (ר' _patch_gap_from_own_closes)."""
    try:
        if not has_closed_today(country_code):
            return
        tz = ZoneInfo(market_data.MARKET_HOURS[country_code]["tz"])
        today = dt.datetime.now(tz).date()
        now_iso = dt.datetime.now().isoformat(timespec="seconds")
        rows = [
            (r["ticker"], r["last_close_date"].isoformat(), float(r["last_close"]), now_iso)
            for _, r in df.iterrows()
            if r.get("last_close_date") == today and pd.notna(r.get("last_close")) and not r.get("thin_print", False)
        ]
        if rows:
            conn.executemany(
                "INSERT INTO own_daily_closes (ticker, close_date, close_price, recorded_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(ticker, close_date) DO UPDATE SET close_price = excluded.close_price, recorded_at = excluded.recorded_at",
                rows,
            )
            conn.commit()
    except Exception as e:  # רישום עזר - לעולם לא מפיל סריקה
        logger.warning("רישום סגירות עצמאיות נכשל: %s", e)


def _patch_gap_from_own_closes(conn, df: pd.DataFrame) -> pd.DataFrame:
    """טיקר עם prev_close_gap (חור בהיסטוריה של yfinance): אם רשמנו בעצמנו את הסגירה של יום המסחר שמיד לפני last_close_date,
    משתמשים בה כבסיס להשוואה - כך הירידה נמדדת כירידה של יום אחד ולא נחשבת כירידה רב-יומית שמתחת לסף (28.10.2026: פועלים
    ולאומי ירדו 4.5% ולא קיבלו התראה)."""
    if df.empty or "prev_close_gap" not in df.columns:
        return df
    try:
        gapped = df[df["prev_close_gap"].fillna(False).astype(bool)]
        for idx in gapped.index:
            ticker, lcd = df.at[idx, "ticker"], df.at[idx, "last_close_date"]
            expected = market_data._expected_last_close_date(lcd, ticker)
            row = conn.execute(
                "SELECT close_price FROM own_daily_closes WHERE ticker = ? AND close_date = ?", (ticker, expected.isoformat())
            ).fetchone()
            if row and row[0]:
                prev, last = float(row[0]), float(df.at[idx, "last_close"])
                df.at[idx, "prev_close"] = prev
                df.at[idx, "prev_close_date"] = expected
                df.at[idx, "pct_change"] = (last / prev - 1.0) * 100.0
                df.at[idx, "prev_close_gap"] = False
                logger.info("%s: בסיס ההשוואה הושלם מסגירה עצמאית של %s (%.2f)", ticker, expected, prev)
    except Exception as e:  # לעולם לא מפיל סריקה - במקרה כשל נשארים עם הנתון המקורי
        logger.warning("השלמת פער מסגירות עצמאיות נכשלה: %s", e)
    return df


def _scan_one_index(
    cfg: dict, index: str, conn, vix_level: float | None = None,
    holdings_value_by_ccy: dict[str, float] | None = None,
    tester_plan=None, owner_active: bool = True,
) -> list[dict]:
    threshold = abs(cfg["drop_threshold_pct"])
    country_code = constituents.INDEX_COUNTRY_CODE[index]
    is_israeli = country_code == "IL"
    currency = constituents.INDEX_CURRENCY[index]
    expected_max_drop_pct = _historical_expected_max_drop_pct(conn)

    logger.info("שולף רשימת מניות עבור מדד %s", index)
    tickers = constituents.get_constituents(index)
    logger.info("נסרקות %d מניות (%s)", len(tickers), index)

    name_map = constituents.get_il_name_map(index) if is_israeli else constituents.get_us_name_map(index)

    df = market_data.fetch_universe_daily_changes(tickers)
    if df.empty:
        logger.warning("לא התקבלו נתוני מחיר עבור אף מניה (%s)", index)
        _record_quality(conn, index, 0, 0, 0)
        _record_diag(conn, index, "fetch_empty", f"tickers={len(tickers)} last_fetch={market_data.LAST_FETCH_DIAG}")
        return []

    # אם מקור הנתונים מפגר (הסגירה האחרונה הזמינה ישנה יותר מיום המסחר האחרון
    # שאמור כבר להיות זמין) - pct_change לא באמת מייצג שינוי של אתמול/היום, אלא
    # השוואה בין שני ימים ישנים יותר. סורקים כאלה עלולים לגרום להתראות שגויות
    # (או להחמיץ ירידה אמיתית של אתמול) - מדלגים עליהם לגמרי במקום להתריע על נתון לא אמין.
    _stale_mask = df.apply(lambda r: market_data.is_data_stale(r["last_close_date"], r["ticker"]), axis=1)
    # 22.9.2026 ניסינו גם לחסום לפי prev_close_gap (הבסיס-להשוואה, לא הסגירה
    # האחרונה עצמה, ישן מדי) - בכוונה טובה (תוקן אז מקרה קיצון אמיתי, פער של
    # 5 ימים), אבל prev_close_gap נדלק גם על פער יום-מסחר אחד רגיל (לא לוקח
    # חגים בחשבון - ר' market_data._expected_last_close_date), אז בפועל זה
    # חסם כמעט את *כל* הסריקה/ההתראות לאורך כל תקופת הפיגור הרחבה של yfinance
    # (17-23.9.2026) - signal_log צנח מ-86 אותות ביום ל-0 לגמרי (19-21.9),
    # לא רק המקרים הבעייתיים שהתיקון התכוון לתפוס (24.9.2026, "איך זה שאין
    # התראות היום"). last_close_date עצמו (is_data_stale למעלה) כבר תופס את
    # המקרה הקריטי באמת - מחיר חי/אחרון שהוא עצמו ישן - בלי התלות-יתר בבסיס
    # ההשוואה. תצוגת "שינוי יומי" בדשבורד עדיין מציגה אזהרת פער בנפרד (ר'
    # prev_close_gap שם) - זה לא השתנה, רק ההחלטה אם *להתריע בכלל*.
    _n_stale = int(_stale_mask.sum())
    if _n_stale:
        logger.warning(
            "%d מניות דולגו (%s) - נתון המחיר האחרון הזמין ישן מדי (מקור הנתונים מפגר)",
            _n_stale, index,
        )
    _total_scanned = len(df)
    df = df[~_stale_mask].copy()
    if df.empty:
        logger.warning("כל נתוני המחיר עבור %s התבררו כישנים מדי - דילוג על הסבב הזה", index)
        _record_quality(conn, index, _total_scanned, _n_stale, 0)
        return []

    _record_own_closes_all(conn, df, country_code)
    df = _patch_gap_from_own_closes(conn, df)

    # בדקות הראשונות אחרי הפתיחה (ובימי חג שלא ידועים ללוח) יאהו עדיין מחזיר רק את הסגירה של אתמול: pct_change הוא של אתמול, לא של
    # היום. התראה על זה = התראה כוזבת (33 כאלה מתוך 2,722, בעיקר ב-10:06). נשארות רק שורות עם נתון של היום - לבעלים ולבודקים כאחד.
    # (סגירות היום הקודם כבר נרשמו למעלה, אז זה לא מאבד שום נתון.)
    _n_all = len(df)
    df = _only_today_data(df, is_israeli)
    if len(df) < _n_all:
        logger.info("%d מניות דולגו (%s) - הנתון האחרון שלהן הוא מאתמול (יאהו עוד לא עדכן את היום)", _n_all - len(df), index)
    if df.empty:
        if owner_active:
            _record_quality(conn, index, _total_scanned, _n_stale, 0)
        return []

    multi_day_window = cfg.get("multi_day_window_days", 3)
    multi_day_threshold = abs(cfg.get("multi_day_threshold_pct", 5.0))
    multi_day_enabled = cfg.get("multi_day_enabled", True)
    df["n_day_change"] = df["history"].apply(
        lambda h: market_data.compute_n_day_change_pct(h, multi_day_window)
    )

    scan_date = israel_today().isoformat()

    if tester_plan:
        try:
            _tester_scan_pass(cfg, index, df, tester_plan, conn, scan_date=scan_date, is_israeli=is_israeli,
                              name_map=name_map, vix_level=vix_level, expected_max_drop_pct=expected_max_drop_pct)
        except Exception:
            logger.exception("זיהוי הבודקים נכשל (%s) - לא משפיע על ההתראות שלך", index)
    if not owner_active:
        return []  # מדד שרק בודק בחר: אין תיעוד, אזור אזהרה או התראה אצלך

    # אימות ירידה: מניה שחוצה את הסף בבת אחת, בלי שנראתה קודם אפילו קרוב אליו,
    # עלולה להיות תקלת ציטוט רגעית (טעות בקריאה בודדת, לא נתון מפגר - זה כבר
    # מטופל למעלה) ולא ירידה אמיתית. לכן ברגע שמניה נכנסת ל"אזור אזהרה"
    # (watch_buffer% לפני הסף), רושמים אותה כמועמדת; רק אם היא נראתה שם *גם*
    # בסריקה קודמת (כלומר נמשכת לפחות סבב סריקה אחד, כ-5 דקות) מתריעים בפועל
    # כשהיא מגיעה לסף עצמו. לא מוסיף עיכוב מעבר לסף שהגדרת - רק דורש שהוא לא
    # ייעלם כבר בסריקה הבאה.
    watch_buffer = abs(cfg.get("drop_confirm_watch_pct", 1.0))
    watch_threshold = max(threshold - watch_buffer, 0.0)
    confirmed = pd.Series(False, index=df.index)
    # thin_print: המחיר של היום מבוסס על נפח זעיר (עסקה בודדת) ולא על מחיר שוק -
    # לא מתריעים ולא נרשמים כמועמדים (5.10.2026, סאמיט: 21 מניות => "ירידה" של
    # 3.8% שלא הייתה קיימת, בפועל <1%).
    _thin = df.get("thin_print")
    _thin = _thin.fillna(False).astype(bool) if _thin is not None else pd.Series(False, index=df.index)
    _record_quality(conn, index, _total_scanned, _n_stale, int(_thin.sum()))
    in_watch_zone = (df["pct_change"] <= -watch_threshold) & ~_thin
    for idx in df[in_watch_zone].index:
        cand_ticker = df.loc[idx, "ticker"]
        cand_pct = float(df.loc[idx, "pct_change"])
        if store_mod.get_watch_candidate(conn, cand_ticker, index, scan_date):
            confirmed.loc[idx] = True
        store_mod.upsert_watch_candidate(conn, cand_ticker, index, scan_date, cand_pct)

    # prev_close_gap - pct_change עבור טיקר כזה הוא בפועל שינוי של כמה ימי
    # מסחר (yfinance דילגה על יום/ימים), לא יום אחד. נגד הסף היומי (threshold,
    # קטן בהרבה) זה מייצר התראות "יומיות" שקריות על ירידה שבאמת נפרשת על
    # כמה ימים - לכן טיקרים כאלה נבדקים מול הסף הרב-יומי (multi_day_threshold,
    # גדול בהרבה) במקום, ומסומנים is_multi_day_only כדי שהטקסט/הכותרת ישקפו
    # את זה נכון ("ירידה מצטברת", לא "ירידה יומית") - בלי לבדות עמודת ⚠️/באנר
    # נפרדת (1.10.2026, "נתב אמת אבל מתויג נכון ומשתמש בסף הנכון", אחרי
    # "אל תוסיף דברים על דעת עצמך" על הניסיון הקודם - באנר נפרד).
    _is_gapped = df.get("prev_close_gap")
    _is_gapped = _is_gapped.fillna(False) if _is_gapped is not None else pd.Series(False, index=df.index)
    single_day_flag = (df["pct_change"] <= -threshold) & confirmed & (~_is_gapped)
    gap_as_multi_day_flag = _is_gapped & (df["pct_change"] <= -multi_day_threshold)
    if multi_day_enabled:
        multi_day_flag = (df["n_day_change"] <= -multi_day_threshold) | gap_as_multi_day_flag
    else:
        multi_day_flag = gap_as_multi_day_flag
    flagged = df[(single_day_flag | multi_day_flag) & ~_thin].copy()
    # מקור שני: מחיר אחרון שנמוך מה-bid החי הוא עסקה ישנה, לא ירידה אמיתית. נבדק רק
    # כשהשוק פתוח והנתון של היום (אחרת אין bid/ask משמעותי).
    if not flagged.empty and is_market_open(index):
        _today = dt.datetime.now(ZoneInfo(market_data.MARKET_HOURS["IL" if is_israeli else "US"]["tz"])).date()
        _cands = [
            (r["ticker"], float(r["last_close"])) for _, r in flagged.iterrows()
            if r.get("last_close_date") == _today
        ]
        _rejected = market_data.find_prints_below_bid(_cands)
        for _t, (_p, _b) in _rejected.items():
            logger.warning("דילוג על %s - המחיר האחרון %.2f נמוך מה-bid החי %.2f (עסקה ישנה)", _t, _p, _b)
        flagged = flagged[~flagged["ticker"].isin(_rejected)].copy()
    flagged["is_multi_day_only"] = multi_day_flag[flagged.index] & ~single_day_flag[flagged.index]
    flagged["severity"] = flagged[["pct_change", "n_day_change"]].min(axis=1)

    logger.info("%d מניות חצו את סף הירידה (יומי/מצטבר) (%s)", len(flagged), index)

    index_change_pct = market_data.fetch_index_proxy_change(index)
    market_regime_tag, market_regime_label = market_data.classify_market_regime(index, vix_level)

    # תיעוד "אות-צל": שומר את הפרופיל המלא של כל מניה שמראה ירידה משמעותית,
    # גם אם לא עברה את סף ההתראה בפועל - כדי שמאגר הנתונים לבדיקת האסטרטגיה
    # יגדל הרבה יותר מהר מקצב ההתראות עצמן (ר' project_strategy_gpt_feedback_overhaul).
    # רץ תמיד, גם כשאין התראה אמיתית הפעם - לכן זה *לפני* ה-return המוקדם.
    _log_shadow_signals(cfg, conn, df, index, is_israeli, name_map, scan_date,
                         index_change_pct, vix_level, market_regime_tag)

    if flagged.empty:
        return []

    dedupe = cfg.get("dedupe_same_day", True)

    reference_position_size = cfg["position_size"].get(currency, 10000)
    max_position_size = cfg.get("max_position_size", {}).get(currency, reference_position_size * 3)
    account_size = (holdings_value_by_ccy or {}).get(currency)
    risk_pct_per_trade = cfg.get("risk_pct_per_trade", 0.75) * strategy_mod.risk_mult()
    max_holding_days = cfg.get("assumed_holding_days", 5)

    results = []
    for _, row in flagged.sort_values("severity").iterrows():
        ticker = row["ticker"]

        if dedupe:
            prior_pct = store_mod.get_todays_alert_pct(conn, ticker, scan_date)
            if prior_pct is not None:
                # לא רק "החמיר בכלל" - חייב להחמיר בלפחות step_pct נוסף, אחרת
                # תנודות זעירות בין סריקות (כל 5 דק') מציפות בהתראות חוזרות על
                # אותה ירידה בפועל. אותה מוסכמה בדיוק כמו step_pct בהתראות עלייה
                # של אחזקות (check_holdings_gains).
                step_pct = abs(cfg.get("drop_alert_step_pct", 2.0)) or 2.0
                if row["pct_change"] > prior_pct - step_pct:
                    logger.info(
                        "דילוג על %s - הירידה לא החמירה ב-%.1f%% נוספים מאז ההתראה הקודמת היום",
                        ticker, step_pct,
                    )
                    continue

            # דדופ נוסף לפי תאריך הנתון עצמו (last_close_date), לא רק לפי scan_date -
            # כי מקור הנתונים לפעמים לא מתעדכן יום-יומיים ברציפות. בלי זה, ברגע
            # שמתחיל יום סריקה חדש (scan_date אחר) אבל הנתון עדיין אותו נתון בדיוק
            # מאתמול, המערכת הייתה שולחת שוב "התראה חדשה" על ירידה שכבר טופלה.
            # בניגוד לדדופ הרגיל (שמאפשר שליחה חוזרת אם הירידה החמירה תוך כדי יום
            # מסחר) - כאן מדלגים תמיד אם כבר נשלחה התראה על אותו last_close_date
            # בדיוק, כי הבדל קטן בציטוט (רעש בין קריאות) לא אומר שהמצב באמת השתנה.
            _close_date = row.get("last_close_date")
            if _close_date is not None:
                prior_pct_same_data = store_mod.get_alert_pct_for_close_date(conn, ticker, _close_date.isoformat())
                if prior_pct_same_data is not None:
                    logger.info(
                        "דילוג על %s - כבר נשלחה התראה על אותו נתון בדיוק (last_close_date=%s), "
                        "מקור הנתונים עדיין לא התעדכן", ticker, _close_date,
                    )
                    continue

        company_name = name_map.get(ticker)
        if not company_name and is_israeli:
            # קובץ הרכיבים לא צריך להיות חסר טיקר ישראלי פעיל - אם קרה, זה סימן
            # שהקובץ מיושן (ר' constituents.get_il_name_map). בכל מקרה, לא רוצים
            # שהטיקר הלטיני יחליק כ"שם חברה" בהודעה - עדיף placeholder בעברית.
            logger.warning("אין שם עברי לטיקר %s ברשימת הרכיבים - קובץ הרכיבים כנראה מיושן", ticker)
            company_name = "מניה ישראלית (שם לא זוהה)"

        volume_ratio = None
        if row.get("last_volume") and row.get("avg_volume_20d"):
            volume_ratio = row["last_volume"] / row["avg_volume_20d"]

        analysis = analysis_mod.classify_drop(
            ticker=ticker,
            yahoo_symbol=ticker,
            company_name=company_name,
            is_israeli=is_israeli,
            pct_change=row["pct_change"],
            close_history=row["history"],
            index_change_pct=index_change_pct,
            cfg=cfg,
            volume_ratio=volume_ratio,
            vix_level=vix_level,
            intraday_recovery_pct=row.get("intraday_recovery_pct"),
        )

        if analysis.reasons == ["ex_dividend"]:
            logger.info("דילוג על %s - הירידה מוסברת ע\"י ניתוק דיבידנד, לא ירידה אמיתית", ticker)
            continue

        if analysis.reasons == ["stock_split"]:
            logger.info("דילוג על %s - הירידה מוסברת ע\"י פיצול מניה, לא ירידה אמיתית", ticker)
            continue

        holding_days = _assumed_holding_days(analysis.overreaction_score, max_holding_days)

        is_multi_day_only = bool(row.get("is_multi_day_only"))

        atr = market_data.compute_atr(row.get("highs"), row.get("lows_series"), row["history"])

        # פרוקסי נזילות: נפח מסחר ממוצע יומי בערך (מטבע מקומי - ₪ ל-TASE, $ לארה"ב).
        # אין נתון spread אמיתי זמין בחינם, ראו הערה ב-strategy._liquidity_adjustment.
        avg_dollar_volume = (
            row["avg_volume_20d"] * row["last_close"] if row.get("avg_volume_20d") is not None else None
        )

        trade_idea = strategy_mod.suggest_strategy(
            last_close=row["last_close"],
            last_low=row.get("last_low"),
            recent_20d_low=row.get("recent_20d_low"),
            overreaction_score=analysis.overreaction_score,
            atr=atr,
            avg_dollar_volume=avg_dollar_volume,
            atr_pct=_atr_pct_for_target(row, scan_date),
        )

        if account_size:
            risk_amount = account_size * risk_pct_per_trade / 100.0
            position_size = fees_mod.compute_risk_based_position_size(
                entry_price=trade_idea.entry_limit,
                stop_price=trade_idea.stop_loss,
                risk_amount=risk_amount,
                reference_size=reference_position_size,
                max_size=max_position_size,
            )
        else:
            position_size = reference_position_size

        net_profit_scenario = fees_mod.compute_net_result(
            country_code=country_code,
            buy_price=trade_idea.entry_limit,
            sell_price=trade_idea.target_base,
            position_size_ccy=position_size,
            holding_days=holding_days,
            fees_cfg=cfg["fees"],
        )
        net_loss_scenario = fees_mod.compute_net_result(
            country_code=country_code,
            buy_price=trade_idea.entry_limit,
            sell_price=trade_idea.stop_loss,
            position_size_ccy=position_size,
            holding_days=holding_days,
            fees_cfg=cfg["fees"],
        )

        net_results = {"profit_scenario": net_profit_scenario, "loss_scenario": net_loss_scenario}

        prior_message_id = store_mod.get_todays_telegram_message_id(conn, ticker, scan_date)

        record = store_mod.build_record(
            scan_date, ticker, company_name, index, row, analysis, trade_idea, net_results,
            expected_max_drop_pct=expected_max_drop_pct,
        )
        record["market_regime"] = market_regime_tag
        prior_snapshot = store_mod.snapshot_alert(conn, scan_date, ticker)
        new_id = store_mod.save_alert(conn, record)
        sector_peers = store_mod.count_todays_sector_alerts(conn, analysis.sector, scan_date, exclude_ticker=ticker)

        message = _format_message(
            ticker, company_name, index, row, analysis, trade_idea,
            net_profit_scenario, net_loss_scenario, currency, position_size,
            multi_day_window, sector_peers, is_multi_day_only, market_regime_label,
            expected_max_drop_pct,
        )

        if notifier.is_message_type_enabled(cfg, "drop_alert"):
            edited = prior_message_id and notifier.edit_telegram(cfg, prior_message_id, message)
            send_failed = False
            new_message_id = None
            if not edited:
                new_message_id = notifier.send_telegram(cfg, message)
                if new_message_id:
                    store_mod.update_telegram_message_id(conn, new_id, new_message_id)
                elif notifier.telegram_active(cfg):
                    send_failed = True
            if send_failed:
                # ההתראה נשמרה לפני השליחה, והדדופ היה חוסם כל ניסיון חוזר ומאבד אותה.
                # מחזירים את השורה למצבה הקודם - הסריקה הבאה (5 דק') תנסה שוב מאפס.
                store_mod.restore_alert(conn, scan_date, ticker, prior_snapshot)
                logger.warning("שליחת טלגרם נכשלה עבור %s - ההתראה בוטלה ותנסה שוב בסריקה הבאה", ticker)
                continue

            if is_multi_day_only:
                desktop_title = f"📉 {ticker} ירדה מצטבר {row.get('n_day_change', 0):.1f}% ב-{multi_day_window} ימים"
            else:
                desktop_title = f"⚠ {ticker} ירדה {row['pct_change']:.1f}%"
            notifier.send_desktop_notification(
                cfg,
                title=desktop_title,
                message=analysis.reason_text[:250],
            )

        # וקטורים מועמדים לניקוד נשמרים לניתוח עתידי (alert_features.py) - לא משפיעים על הניקוד, ולעולם לא מפילים התראה
        try:
            alert_features.save(conn, new_id, alert_features.compute(row))
        except Exception as _feat_err:
            logger.debug("שמירת alert_features נכשלה עבור %s: %s", ticker, _feat_err)

        results.append({
            "ticker": ticker, "pct_change": row["pct_change"],
            "reason_text": analysis.reason_text, "overreaction_verdict": analysis.overreaction_verdict,
        })

    return results


def _atr_pct_for_target(row, scan_date: str):
    """ATR14 באחוזים של המניה לחישוב היעד האישי (strategy.atr_target_pct), רק מ-strategy.ATR_TARGET_FROM ואילך. None = יעד קבוע."""
    if str(scan_date) < strategy_mod.ATR_TARGET_FROM:
        return None
    try:
        return alert_features.compute(row).get("atr_pct")
    except Exception as e:  # היעד האישי לעולם לא מפיל התראה - נופלים ליעד הקבוע
        logger.debug("חישוב atr_pct ליעד נכשל: %s", e)
        return None


def _tester_scan_pass(cfg: dict, index: str, df: pd.DataFrame, plan, conn, *, scan_date: str, is_israeli: bool,
                      name_map: dict, vix_level, expected_max_drop_pct) -> int:
    """זיהוי והתראות לכל בודק לפי הסף/המדדים/הסיגנל שלו, על אותו df של הסריקה. מחזיר כמה הודעות נשלחו. שום כתיבה למסד שלך."""
    testers = plan.for_index(index)
    if not testers:
        return 0
    buffer_pct = abs(cfg.get("drop_confirm_watch_pct", 1.0))
    window = cfg.get("multi_day_window_days", 3)
    market_open = is_market_open(index)
    flagged_by = {}
    for t in testers:
        base = tester_scan.needs_baseline(t, index)
        fl, changed = tester_scan.flag(df, t.prefs, t.state, index, scan_date, buffer_pct, baseline=base)
        if changed:
            t.dirty = True
        flagged_by[t.uid] = (fl, base)
    tickers = {r["ticker"]: r for fl, _ in flagged_by.values() for _, r in fl.iterrows()}
    # אימות שני כמו אצלך: מחיר אחרון מתחת ל-bid החי = עסקה ישנה, לא ירידה אמיתית (רק כשהשוק פתוח והנתון של היום)
    rejected = {}
    if tickers and market_open:
        today = dt.datetime.now(ZoneInfo(market_data.MARKET_HOURS["IL" if is_israeli else "US"]["tz"])).date()
        cands = [(tk, float(r["last_close"])) for tk, r in tickers.items() if r.get("last_close_date") == today]
        rejected = market_data.find_prints_below_bid(cands)
    content: dict = {}   # הודעה/סיגנל לכל טיקר, מחושבים פעם אחת גם אם כמה בודקים צריכים אותו
    ctx = {"index_change": None, "loaded": False}
    sent = 0
    for t in testers:
        fl, base = flagged_by[t.uid]
        count = 0
        for _, row in fl.iterrows():
            ticker = row["ticker"]
            if ticker in rejected:
                continue
            close_date = row.get("last_close_date")
            if close_date is None or pd.isna(close_date):
                continue
            if tester_scan.already_sent(t.state, index, ticker, close_date):
                continue
            if base:
                tester_scan.mark_sent(t, index, ticker, close_date)  # הרצה ראשונה למדד: מה שכבר ירד נרשם בשקט, לא מציפים
                continue
            if ticker not in content:
                content[ticker] = _tester_alert_content(cfg, index, row, conn, name_map, is_israeli, vix_level,
                                                        expected_max_drop_pct, window, scan_date, ctx)
            c = content[ticker]
            if c is None:
                tester_scan.mark_sent(t, index, ticker, close_date)  # דיבידנד/פיצול: לא ירידה אמיתית
                continue
            multi_only = bool(row["is_multi_day_only"])
            if not tester_telegram.wants(t.prefs, "drop", index=index, signal=c["signal"], drop_pct=row["pct_change"],
                                         multi_day_only=multi_only, n_day_pct=row["severity"]):
                continue  # לא נרשם כנשלח: אם הסיגנל ישתנה לאחד שביקש - תישלח בסבב הבא
            if count >= tester_scan.MAX_SENDS_PER_TESTER:
                logger.warning("בודק %s הגיע לתקרת %d הודעות בריצה אחת - השאר בסבב הבא", t.uid, count)
                break
            msg = c["multi"] if multi_only else c["single"]
            if tester_telegram.send_to(cfg, t.chat_id, msg):
                tester_scan.mark_sent(t, index, ticker, close_date)
                count += 1
        if base:
            tester_scan.finish_baseline(t, index)
        tester_scan.prune(t, israel_today())
        sent += count
    return sent


def _tester_alert_content(cfg, index, row, conn, name_map, is_israeli, vix_level, expected_max_drop_pct, window, scan_date, ctx):
    """הודעת ההתראה (יומית ומצטברת) והסיגנל לטיקר, בלי שום כתיבה למסד. None אם הירידה מוסברת בדיבידנד/פיצול."""
    ticker = row["ticker"]
    currency = constituents.INDEX_CURRENCY[index]
    company_name = name_map.get(ticker) or ("מניה ישראלית (שם לא זוהה)" if is_israeli else None)
    if not ctx["loaded"]:
        ctx["index_change"] = market_data.fetch_index_proxy_change(index)
        ctx["loaded"] = True
    volume_ratio = None
    if row.get("last_volume") and row.get("avg_volume_20d"):
        volume_ratio = row["last_volume"] / row["avg_volume_20d"]
    analysis = analysis_mod.classify_drop(
        ticker=ticker, yahoo_symbol=ticker, company_name=company_name, is_israeli=is_israeli,
        pct_change=row["pct_change"], close_history=row["history"], index_change_pct=ctx["index_change"], cfg=cfg,
        volume_ratio=volume_ratio, vix_level=vix_level, intraday_recovery_pct=row.get("intraday_recovery_pct"),
    )
    if analysis.reasons in (["ex_dividend"], ["stock_split"]):
        return None
    atr = market_data.compute_atr(row.get("highs"), row.get("lows_series"), row["history"])
    avg_dollar_volume = row["avg_volume_20d"] * row["last_close"] if row.get("avg_volume_20d") is not None else None
    idea = strategy_mod.suggest_strategy(
        last_close=row["last_close"], last_low=row.get("last_low"), recent_20d_low=row.get("recent_20d_low"),
        overreaction_score=analysis.overreaction_score, atr=atr, avg_dollar_volume=avg_dollar_volume,
        atr_pct=_atr_pct_for_target(row, scan_date),
    )
    peers = store_mod.count_todays_sector_alerts(conn, analysis.sector, scan_date, exclude_ticker=ticker)
    args = (ticker, company_name, index, row, analysis, idea, None, None, currency, None, window, peers)
    return {
        "signal": _entry_signal(index, row, analysis),
        "single": _format_message(*args, False, None, expected_max_drop_pct),
        "multi": _format_message(*args, True, None, expected_max_drop_pct),
    }


def _entry_signal(index: str, row, analysis) -> str:
    """אותו חישוב סיגנל כמו בהודעה עצמה (_format_message): buy / wait / avoid."""
    sig, _ = strategy_mod.entry_signal(
        index, row["pct_change"], analysis.intraday_recovery_pct, analysis.dist_from_ma50_pct,
        sector=analysis.sector, alert_hour=israel_now().hour,
    )
    return sig


def _assumed_holding_days(overreaction_score: int, max_days: int) -> int:
    """ימי החזקה משוערים (לצורך דמי הניהול היחסיים בחישוב הנטו) - נבחר דינמית
    לפי עוצמת אות תגובת-היתר: איתות חזק = ריבאונד צפוי מהיר יותר = פחות ימים,
    לעולם לא יותר מ-max_days (המטרה היא מימוש מהיר, לא החזקה ארוכה)."""
    if overreaction_score >= 70:
        return min(2, max_days)
    if overreaction_score >= 45:
        return min(3, max_days)
    return max_days


CURRENCY_DISPLAY = {"ILS": 'ש"ח', "USD": "$"}


def _signed(value: float, decimals: int = 0, suffix: str = "") -> str:
    """מספר עם סימן (+/-) שנשאר לפני המספר גם בתוך טקסט עברי (RTL) - עטוף ב-
    LRI/PDI (בידוד כיווניות LTR מפורש) כדי למנוע היפוך ויזואלי של הסימן.
    LRM (סימן בודד) לא היה מספיק אמין בטלגרם - ה-isolate חזק/עקבי יותר."""
    return f"⁦{value:+,.{decimals}f}{suffix}⁩"


def _format_price(value: float, currency: str, with_unit: bool = True) -> str:
    """מציג מחיר בפורמט שניתן להזין ישירות בהזמנת קנייה אצל הברוקר: לישראל
    באגורות ומעוגל למספר שלם (ככה TASE מציגה ומקבלת הזמנות בפועל, לא בש"ח
    עשרוני), לארה"ב בדולרים עם 2 ספרות אחרי הנקודה כמקובל."""
    if currency == "ILS":
        return f"{value*100:,.0f}" + (" אג'" if with_unit else "")
    return f"${value:,.2f}"


def _format_header_price(value: float, currency: str) -> str:
    """מחיר לכותרת בסוגריים: אגורות בלבד (לישראל), או $ רגיל (לארה"ב)."""
    if currency == "ILS":
        return f"({_format_price(value, currency, with_unit=False)})"
    return f"(${value:,.2f})"


def _level_text(value: float, currency: str) -> str:
    """שער כניסה/יעד/סטופ בהודעה: מספר עגול - מ-100 ומעלה לעשרות הקרובות, מתחת לשלם (ת"א באגורות, ארה"ב בדולרים)."""
    v = value * 100 if currency == "ILS" else value
    v = round(v / 10) * 10 if abs(v) >= 100 else round(v)
    return f"{v:,.0f}" if currency == "ILS" else f"${v:,.0f}"


def _format_message(ticker, company_name, index, row, analysis, trade_idea,
                     net_profit, net_loss, currency, position_size,
                     multi_day_window=3, sector_peers=0, is_multi_day_only=False,
                     market_regime_label: str | None = None,
                     expected_max_drop_pct: float | None = None) -> str:
    """התראת ירידה בקצרה (באותה שפה של האתר): כותרת, סיגנל וניקוד, כניסה/יעד/סטופ בשערים עגולים, שני הציונים והסיבה.
    שורת אזהרה וחדשות מופיעות רק כשיש מה להראות. פרטים מלאים - בדשבורד."""
    display_name = company_name or ticker
    n_day_change = row.get("n_day_change")
    if is_multi_day_only and pd.notna(n_day_change):
        header = f"📉 <b>{display_name} {_signed(n_day_change, 1, '%')} ב-{multi_day_window} ימים</b>"
    else:
        header = f"⚠️ <b>{display_name} {_signed(row['pct_change'], 1, '%')}</b>"
    sub = f"{ticker.replace('.TA', '')} · {index}"  # טיקר ומדד (ובת"א גם מספר ני"ע) צמודים לשם המניה
    if ticker.endswith(".TA"):
        _sid = constituents.get_tase_security_id_map().get(ticker)
        if _sid is not None and pd.notna(_sid):
            sub += f" · {int(_sid)}"

    _hour = israel_now().hour
    _sig, _ = strategy_mod.entry_signal(
        index, row["pct_change"], analysis.intraday_recovery_pct, analysis.dist_from_ma50_pct,
        sector=analysis.sector, alert_hour=_hour,
    )
    _score = strategy_mod.signal_score(
        index, row["pct_change"], analysis.intraday_recovery_pct, analysis.dist_from_ma50_pct, analysis.sector, _hour,
    )[0]
    # קבוצות מופרדות בשורה ריקה, ופריט בשורה - לא שורה רצופה
    lines = [
        header,
        sub,
        "",
        f"{strategy_mod.SIGNAL_EMOJI[_sig]} <b>{strategy_mod.SIGNAL_LABEL[_sig]}</b> · ניקוד {max(_score, 0)}/{strategy_mod.MAX_SIGNAL_SCORE}",
        "",
        f"כניסה: {_level_text(trade_idea.entry_limit, currency)}",
        f"יעד: {_level_text(row['last_close'] * (1 + strategy_mod.alert_target_frac(getattr(trade_idea, 'target_pct', None))), currency)}",
        f"סטופ: {_level_text(trade_idea.stop_loss, currency)}",
        "",
        f"תגובת יתר: {analysis.overreaction_score}/100",
    ]
    if analysis.quality and analysis.quality.tier != "unknown":
        lines.append(f"איכות פונדמנטלית: {analysis.quality.score}/100")
    if expected_max_drop_pct is not None and expected_max_drop_pct > abs(row["pct_change"]):
        lines.append(f"צפי נמוך: {_signed(-expected_max_drop_pct, 1, '%')}")
    lines += ["", f"📌 {analysis.reason_text.split(' | ')[0]}"]

    extra = []
    if sector_peers >= 2 and analysis.sector:
        extra.append(f"🔻 עוד {sector_peers} מניות מהסקטור ({sector_he(analysis.sector)}) ירדו היום")
    if analysis.has_headlines:
        links = " · ".join(
            f'<a href="{h["link"]}">{h.get("source", "חדשות")}</a>' if h.get("link") else h.get("source", "חדשות")
            for h in analysis.headlines[:2]
        )
        extra.append(f"📰 {links}")
    if extra:
        lines += [""] + extra
    return "\n".join(lines)
