"""טעינת קובץ ההגדרות config.yaml."""
import os
import yaml

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT_DIR, "config.yaml")
CONFIG_EXAMPLE_PATH = os.path.join(ROOT_DIR, "config.example.yaml")


def load_config(path: str = CONFIG_PATH) -> dict:
    # config.yaml מקומי (עם הטוקן האמיתי) לא קיים בסביבת ענן (GitHub Actions /
    # Streamlit Cloud) - שם config.example.yaml המחובר ל-git משמש בסיס, והסודות
    # (טוקן טלגרם וכו') מוזרקים ממשתני סביבה במקום מהקובץ. מקומית זה לא משתנה.
    load_path = path if os.path.exists(path) else CONFIG_EXAMPLE_PATH
    with open(load_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    if tester_mode() and load_path == CONFIG_EXAMPLE_PATH:
        _apply_tester_defaults(cfg)

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if bot_token:
        cfg.setdefault("telegram", {})["bot_token"] = bot_token
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if chat_id:
        cfg.setdefault("telegram", {})["chat_id"] = chat_id
    return cfg


def _apply_tester_defaults(cfg: dict) -> None:
    """בודק שעוד לא שינה שום הגדרה: ברירות המחדל שלו (לא של הבעלים). טלגרם דלוק (כדי שהחיבור יעבוד), וסיכומי בוקר/יומי/שבועי,
    סימני התאוששות והודעות הבריאות של המערכת כבויים - הוא מדליק מה שרוצה בסיידבר שלו."""
    cfg.setdefault("telegram", {})["enabled"] = True
    types = dict(cfg.get("telegram_message_types") or {})
    for key in ("reversal_alert", "morning_summary", "daily_summary", "weekly_report",
                "health_startup", "health_heartbeat", "health_dashboard"):
        types[key] = False
    cfg["telegram_message_types"] = types


def tester_default_cfg(cfg: dict) -> dict:
    """ההגדרות שבודק שלא שינה כלום רואה בסיידבר שלו: ההגדרות שלך (בענן) + ברירות המחדל של בודק. הסורק משתמש בהן כשאין לבודק prefs שמורים."""
    import copy
    out = copy.deepcopy(cfg)
    _apply_tester_defaults(out)
    return out


def tester_user() -> str:
    """מזהה הבודק של האתר הזה (TESTER_USER, נקבע בקובץ הכניסה שלו: michal.py / zeevi.py). ריק = אתר בודק אנונימי/זמני."""
    return os.environ.get("TESTER_USER", "").strip().lower()


def tester_mode() -> bool:
    """מצב בודק (TESTER_MODE=1 ב-Secrets של אפליקציה נפרדת בענן): האתר מתחיל נקי מהנתונים האישיים של הבעלים, הבודק מזין את שלו,
    ושום דבר לא נדחף לגיט. נתוני השוק/הסריקה (ההתראות) נשארים עדכניים."""
    return os.environ.get("TESTER_MODE", "").strip().lower() in ("1", "true", "yes")


_SPLIT_SCAN_STATE_TABLES = ("holding_state", "price_alert_triggers")
# נתוני בעלים שהיו פעם בתוך alerts.db (לפני הפיצול ל-user.db, 19.11.2026; נמחקו מהמסד ב-3.12.2026). עותק בודק שנבנה ממקור ישן מנוקה מהם.
_LEGACY_OWNER_TABLES = ("closed_trades", "price_alerts", "watchlist")
_LEGACY_OWNER_COLUMNS = {
    "bought": "0", "actual_entry_price": "NULL", "actual_qty": "NULL", "bought_at": "NULL", "holding_stop_price": "NULL",
    "is_manual_trade": "0", "last_gain_alert_pct": "NULL", "stop_alert_active": "0", "target_alert_active": "0", "hold_alert_sent": "0",
}
_tester_verified_src_mtime: float | None = None  # פעם אחת לכל גרסת מקור בתהליך: בדיקת זיהום (ר' _tester_contaminated)


def _tester_contaminated(dst: str) -> bool:
    """העותק (alerts_tester.db) לא אמור להכיל שום נתון של בעלים: נתוני הבודק עצמו נמצאים ב-user_tester.db, ומצב התראות האחזקה
    של הבעלים (holding_state / price_alert_triggers) לא שייך לו. כל שורה כזו = מזוהם. כל שגיאה = מזוהם (בצד הבטוח לפרטיות: בונים מחדש)."""
    import sqlite3
    conn = sqlite3.connect(dst)
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in _SPLIT_SCAN_STATE_TABLES + _LEGACY_OWNER_TABLES:
            if table in names and conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
                return True
        cols = {r[1] for r in conn.execute("PRAGMA table_info(alerts)")}
        if "bought" in cols and conn.execute("SELECT COUNT(*) FROM alerts WHERE bought=1 OR is_manual_trade=1").fetchone()[0]:
            return True
        return False
    except Exception:
        return True
    finally:
        conn.close()


def _tester_build(src: str, dst: str) -> None:
    """בונה עותק נקי אטומית: מעתיקים ומנקים בקובץ זמני, ורק אז מחליפים - כך אף פעם לא נשאר עותק חצי-מנוקה."""
    import shutil
    import sqlite3

    tmp = dst + ".new"
    shutil.copyfile(src, tmp)
    conn = sqlite3.connect(tmp)
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # מצב הסורק לאחזקות/התראות המחיר של הבעלים (ה-id-ים שלהם עלולים להתנגש עם של הבודק ב-user_tester.db)
        for table in _SPLIT_SCAN_STATE_TABLES + _LEGACY_OWNER_TABLES:
            if table in names:
                conn.execute(f"DELETE FROM {table}")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(alerts)")}
        sets = [f"{c}={v}" for c, v in _LEGACY_OWNER_COLUMNS.items() if c in cols]
        if sets:
            conn.execute("UPDATE alerts SET " + ", ".join(sets))
        conn.commit()
    finally:
        conn.close()
    os.replace(tmp, dst)


def _tester_db(src: str) -> str:
    """עותק פרטי של alerts.db לבודק (alerts_tester.db): רק נתוני סריקה - נתוני הבודק עצמו ב-user_tester.db (store.user_db_path).
    נבנה מחדש (נקי) בכל פעם שהמקור משתנה: אין מה למזג ואין מה לאבד."""
    global _tester_verified_src_mtime

    dst = os.path.join(ROOT_DIR, "alerts_tester.db")
    marker = dst + ".src"
    try:
        src_m = os.path.getmtime(src)
    except OSError:
        return src
    if _tester_verified_src_mtime == src_m and os.path.exists(dst):
        return dst
    try:
        with open(marker) as _mf:
            last = float(_mf.read())
    except Exception:
        last = 0.0
    if not os.path.exists(dst) or src_m > last or _tester_contaminated(dst):
        try:
            _tester_build(src, dst)
        except OSError:
            # Windows: העותק פתוח בתהליך אחר (חיבור שמור של סשן קודם) ולכן אי אפשר להחליף אותו; ממשיכים עם העותק הקיים ובונים שוב בפעם
            # הבאה. אם אין עותק בכלל - אין מה להמשיך איתו, והשגיאה עולה. (בענן, Linux, ההחלפה תמיד מצליחה.)
            try:
                os.remove(dst + ".new")
            except OSError:
                pass
            if not os.path.exists(dst):
                raise
            return dst
    with open(marker, "w") as f:
        f.write(str(src_m))
    _tester_verified_src_mtime = src_m
    return dst


def db_path(cfg: dict) -> str:
    p = cfg.get("alert_log_db", "alerts.db")
    if not os.path.isabs(p):
        p = os.path.join(ROOT_DIR, p)
    if tester_mode():
        return _tester_db(p)
    return p
