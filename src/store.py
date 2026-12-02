"""אחסון התראות ב-SQLite מקומי - משמש גם לדדופ יומי וגם כמקור נתונים לדשבורד."""
import os
import sqlite3
import datetime as dt
import json

import pandas as pd

from .market_hours import israel_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_date TEXT NOT NULL,
    scan_ts TEXT NOT NULL,
    ticker TEXT NOT NULL,
    company_name TEXT,
    index_name TEXT,
    pct_change REAL,
    last_close REAL,
    prev_close REAL,
    reason_text TEXT,
    reasons_json TEXT,
    headlines_json TEXT,
    overreaction_verdict TEXT,
    overreaction_score INTEGER,
    entry_limit REAL,
    target_base REAL,
    stop_loss REAL,
    net_result_json TEXT,
    UNIQUE(scan_date, ticker)
);
CREATE TABLE IF NOT EXISTS price_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    company_name TEXT,
    index_name TEXT,
    target_price REAL NOT NULL,
    direction TEXT NOT NULL,
    created_at TEXT NOT NULL,
    triggered_at TEXT,
    active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS watchlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    company_name TEXT,
    index_name TEXT,
    entry_price REAL NOT NULL,
    added_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS summary_log (
    kind TEXT NOT NULL,
    sent_date TEXT NOT NULL,
    PRIMARY KEY (kind, sent_date)
);
CREATE TABLE IF NOT EXISTS drop_candidates (
    ticker TEXT NOT NULL,
    index_name TEXT NOT NULL,
    watch_date TEXT NOT NULL,
    best_pct_change REAL,
    PRIMARY KEY (ticker, index_name, watch_date)
);
CREATE TABLE IF NOT EXISTS scan_heartbeat (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_scan_ts TEXT
);
CREATE TABLE IF NOT EXISTS scan_quality (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_date TEXT NOT NULL,
    scan_ts TEXT NOT NULL,
    index_name TEXT NOT NULL,
    total INTEGER,
    stale INTEGER,
    thin INTEGER
);
CREATE INDEX IF NOT EXISTS idx_scan_quality_date ON scan_quality (scan_date);
CREATE TABLE IF NOT EXISTS scan_diag (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    index_name TEXT,
    stage TEXT NOT NULL,
    message TEXT
);
CREATE TABLE IF NOT EXISTS signal_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_date TEXT NOT NULL,
    scan_ts TEXT NOT NULL,
    ticker TEXT NOT NULL,
    company_name TEXT,
    index_name TEXT,
    pct_change REAL,
    last_close REAL,
    was_alerted INTEGER DEFAULT 0,
    zscore REAL,
    rsi REAL,
    volume_ratio REAL,
    vix_level REAL,
    intraday_recovery_pct REAL,
    residual_drop_pct REAL,
    dist_from_ma50_pct REAL,
    market_regime TEXT,
    overreaction_score INTEGER,
    quality_score REAL,
    quality_tier TEXT,
    rebound_tier TEXT,
    outcome_resolved INTEGER DEFAULT 0,
    outcome_json TEXT,
    UNIQUE(scan_date, ticker)
);
CREATE TABLE IF NOT EXISTS closed_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER,
    ticker TEXT NOT NULL,
    company_name TEXT,
    index_name TEXT,
    currency TEXT,
    entry_price REAL,
    qty REAL,
    entry_at TEXT,
    exit_price REAL,
    exit_at TEXT,
    forecast_entry_limit REAL,
    forecast_target REAL,
    forecast_stop REAL,
    forecast_score INTEGER,
    forecast_verdict TEXT,
    holding_days INTEGER,
    gross_pnl REAL,
    net_pnl REAL,
    net_pct REAL,
    is_manual_trade INTEGER DEFAULT 0,
    closed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS own_daily_closes (
    ticker TEXT NOT NULL,
    close_date TEXT NOT NULL,
    close_price REAL NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (ticker, close_date)
);
"""


# ---------------------------------------------------------------------------
# פריסת הנתונים (שלב 3 בתוכנית פיצול ה-DB, DB_SPLIT_PLAN.md סעיף 11):
#   "legacy" (ברירת מחדל): הכול ב-alerts.db, כמו תמיד.
#   "split": נתוני המשתמש ב-user.db (מחובר לאותו חיבור כ-`user`), מצב התראות האחזקה והפעלות התראות מחיר בטבלאות של הסורק.
# מתג: db_layout ב-config.yaml, או configure_layout(cfg) / set_layout(...) בבדיקות.
# ---------------------------------------------------------------------------
_LAYOUT = "legacy"


def set_layout(layout: str) -> None:
    global _LAYOUT
    _LAYOUT = layout if layout in ("legacy", "split") else "legacy"


def layout() -> str:
    return _LAYOUT


def configure_layout(cfg: dict | None) -> None:
    """מתג מההגדרות (db_layout); משתנה סביבה DB_LAYOUT גובר עליו (לבדיקות ולמעבר מבוקר)."""
    set_layout(os.environ.get("DB_LAYOUT") or (cfg or {}).get("db_layout", "legacy"))


def is_split() -> bool:
    return _LAYOUT == "split"


def user_table(name: str) -> str:
    """שם הטבלה לשימוש ב-SQL: `closed_trades` בפריסה הישנה, `user.closed_trades` ב-split."""
    return f"user.{name}" if (is_split() and name in _db_split().USER_TABLES) else name


def user_db_path(scan_db_path: str) -> str:
    """alerts.db -> user.db. מצב בודק (alerts_tester.db) מקבל user_tester.db פרטי - לעולם לא את user.db האמיתי של הבעלים."""
    folder = os.path.dirname(os.path.abspath(scan_db_path))
    tester = os.path.basename(scan_db_path).startswith("alerts_tester")
    return os.path.join(folder, "user_tester.db" if tester else "user.db")


def _db_split():
    from . import db_split
    return db_split


def _attach_split(conn: sqlite3.Connection, db_path: str) -> None:
    ds = _db_split()
    conn.execute("ATTACH DATABASE ? AS user", (user_db_path(db_path),))
    conn.executescript(ds.USER_DDL_IF_NOT_EXISTS.replace("CREATE TABLE IF NOT EXISTS ", "CREATE TABLE IF NOT EXISTS user."))
    conn.executescript(ds.SCAN_STATE_DDL_IF_NOT_EXISTS)


def get_conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    for column_def in (
        "company_name TEXT", "outcome TEXT", "sector TEXT", "telegram_message_id INTEGER",
        "bought INTEGER DEFAULT 0", "actual_entry_price REAL", "actual_qty REAL", "bought_at TEXT",
        "last_gain_alert_pct REAL", "stop_alert_active INTEGER DEFAULT 0", "holding_stop_price REAL",
        "target_alert_active INTEGER DEFAULT 0", "hold_alert_sent INTEGER DEFAULT 0",
        "quality_tier TEXT", "quality_score INTEGER", "quality_flags_json TEXT", "rebound_tier TEXT",
        "is_manual_trade INTEGER DEFAULT 0", "last_close_date TEXT",
        "zscore REAL", "rsi REAL", "volume_ratio REAL", "vix_level REAL", "intraday_recovery_pct REAL",
        "market_regime TEXT",
        "reversal_low_price REAL", "reversal_alert_sent INTEGER DEFAULT 0",
        "residual_drop_pct REAL", "dist_from_ma50_pct REAL",
        "reversal_expired INTEGER DEFAULT 0",
        "day_low_price REAL",
        "expected_max_drop_pct REAL",
        "target_pct REAL",   # 2.12.2026: היעד האישי של ההתראה באחוזים (strategy.atr_target_pct); NULL = היעד הקבוע
    ):
        try:
            conn.execute(f"ALTER TABLE alerts ADD COLUMN {column_def}")
        except sqlite3.OperationalError:
            pass  # העמודה כבר קיימת (מסד נתונים ישן יותר)
    try:
        conn.execute("ALTER TABLE closed_trades ADD COLUMN is_manual_trade INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # העמודה כבר קיימת (מסד נתונים ישן יותר)
    conn.commit()
    if is_split():
        _attach_split(conn, db_path)
        conn.commit()
    return conn


def was_summary_sent(conn: sqlite3.Connection, kind: str, sent_date: str) -> bool:
    """נשלחה כבר הודעת סיכום (יומי/בוקר/שבועי) בתאריך הזה? מונע שליחה כפולה כש-
    scan.yml בענן מריץ את סקריפט הסיכום בכל סריקה (כל 5 דק') בתוך חלון הזמן שלו -
    בלי זה, כל הרצה בתוך החלון הייתה שולחת הודעת טלגרם נוספת."""
    cur = conn.execute("SELECT 1 FROM summary_log WHERE kind = ? AND sent_date = ?", (kind, sent_date))
    return cur.fetchone() is not None


def mark_summary_sent(conn: sqlite3.Connection, kind: str, sent_date: str) -> None:
    conn.execute("INSERT OR IGNORE INTO summary_log (kind, sent_date) VALUES (?, ?)", (kind, sent_date))
    conn.commit()


def get_todays_alert_pct(conn: sqlite3.Connection, ticker: str, scan_date: str) -> float | None:
    """שינוי האחוז (pct_change) של ההתראה האחרונה שכבר נשלחה היום עבור טיקר זה,
    אם יש, אחרת None. משמש כדי לשלוח שוב התראה אם הירידה החמירה (למשל לאחר
    שהעלית את אחוז הסף, או שהמניה פשוט המשיכה לרדת) - במקום לדלג בגלל דדופ יומי גורף."""
    cur = conn.execute(
        "SELECT pct_change FROM alerts WHERE ticker = ? AND scan_date = ? LIMIT 1", (ticker, scan_date)
    )
    row = cur.fetchone()
    return row[0] if row else None


def get_todays_telegram_message_id(conn: sqlite3.Connection, ticker: str, scan_date: str) -> int | None:
    """message_id של הודעת הטלגרם האחרונה שכבר נשלחה היום עבור טיקר זה, אם יש -
    כדי לערוך אותה במקום לשלוח הודעה כפולה כשההתראה מתעדכנת (ירידה שהחמירה)."""
    cur = conn.execute(
        "SELECT telegram_message_id FROM alerts WHERE ticker = ? AND scan_date = ? LIMIT 1", (ticker, scan_date)
    )
    row = cur.fetchone()
    return row[0] if row else None


def mark_as_bought(
    conn: sqlite3.Connection, alert_id: int, actual_entry_price: float, actual_qty: float,
    bought_at: str | None = None, holding_stop_price: float | None = None,
    is_manual_trade: bool = False,
) -> None:
    """מסמן התראה כ'נקנתה בפועל' עם מחיר וכמות אמיתיים - לצורך מעקב רווח/הפסד
    אמיתי מול המחיר הנוכחי, בנוסף לתרחיש התיאורטי שכבר מוצג בהתראה עצמה.
    bought_at אופציונלי - תאריך ביצוע בפועל (אם לא הוזן באותו רגע, למשל עסקה
    שכבר בוצעה קודם), אחרת נופל חזרה לרגע הנוכחי. holding_stop_price - קו
    הסטופ-לוס (מבוסס ATR בזמן הקנייה) נקבע *פעם אחת* כאן ונשאר קבוע לכל אורך
    ההחזקה - בדיוק כמו סטופ אמיתי אצל ברוקר, לא מתעדכן עם תנודתיות עתידית.
    is_manual_trade - עסקה שבוצעה על דעת המשקיע ולא לפי התראת המערכת/האסטרטגיה -
    לא נמחקת, רק מסומנת כך שאפשר לסנן אותה מסטטיסטיקת ביצועי האסטרטגיה."""
    if is_split():  # כותב יחיד: המשתמש -> user.db בלבד (אסור לגעת ב-alerts / holding_state: אלה של הסורק)
        conn.execute(
            "INSERT OR REPLACE INTO user.positions (alert_id, entry_price, qty, bought_at, stop_price, is_manual) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (alert_id, actual_entry_price, actual_qty, bought_at or dt.datetime.now().isoformat(timespec="seconds"),
             holding_stop_price, 1 if is_manual_trade else 0),
        )
        if is_manual_trade:
            conn.execute("INSERT OR REPLACE INTO user.alert_flags (alert_id, is_manual) VALUES (?, 1)", (alert_id,))
        conn.commit()
        return
    conn.execute(
        "UPDATE alerts SET bought = 1, actual_entry_price = ?, actual_qty = ?, bought_at = ?, "
        "holding_stop_price = ?, is_manual_trade = ? WHERE id = ?",
        (
            actual_entry_price, actual_qty,
            bought_at or dt.datetime.now().isoformat(timespec="seconds"),
            holding_stop_price, 1 if is_manual_trade else 0, alert_id,
        ),
    )
    conn.commit()


def update_holding_stop_price(conn: sqlite3.Connection, alert_id: int, holding_stop_price: float) -> None:
    """מילוי retroactive של קו סטופ (ATR) לאחזקה שנקנתה לפני שהמנגנון הזה נוסף -
    נקרא פעם אחת בלבד (רק אם עדיין NULL), ואז הוא קבוע בדיוק כמו אחזקה חדשה."""
    if is_split():
        conn.execute("UPDATE user.positions SET stop_price = ? WHERE alert_id = ?", (holding_stop_price, alert_id))
        conn.commit()
        return
    conn.execute("UPDATE alerts SET holding_stop_price = ? WHERE id = ?", (holding_stop_price, alert_id))
    conn.commit()


def remove_rows_once(conn: sqlite3.Connection, key: str, table: str, rows: list[dict]) -> int:
    """מחיקה חד-פעמית של רשומות לפי id, רק אם הן עדיין זהות (טיקר/תאריך/מחיר) למה שזוהה - רשומה שהשתנתה לא נמחקת.
    נרשם ב-maintenance כדי לא לרוץ שוב. מחזיר כמה נמחקו (0 אם כבר בוצע)."""
    conn.execute("CREATE TABLE IF NOT EXISTS maintenance (key TEXT PRIMARY KEY, done_at TEXT, detail TEXT)")
    if conn.execute("SELECT 1 FROM maintenance WHERE key = ?", (key,)).fetchone():
        return 0
    deleted = 0
    for r in rows:
        cur = conn.execute(
            f"DELETE FROM {table} WHERE id = ? AND ticker = ? AND scan_date = ? AND ABS(last_close - ?) < 1e-9",
            (r["id"], r["ticker"], r["scan_date"], r["last_close"]),
        )
        deleted += cur.rowcount
    conn.execute("INSERT INTO maintenance (key, done_at, detail) VALUES (?, ?, ?)",
                 (key, dt.datetime.now().isoformat(timespec="seconds"), f"deleted {deleted} of {len(rows)} from {table}"))
    conn.commit()
    return deleted


def save_closed_trade(conn: sqlite3.Connection, record: dict) -> int:
    """שומר עסקה שנסגרה בפועל (מכירה) - היסטוריה קבועה שלא נמחקת, בניגוד לשדות
    האחזקה הפעילה בטבלת alerts שמתאפסים ב-unmark_as_bought. נקרא תמיד *לפני*
    unmark_as_bought, כדי שהמידע על הכניסה/תחזית יישמר לצמיתות."""
    record = {**record, "closed_at": dt.datetime.now().isoformat(timespec="seconds")}
    record["is_manual_trade"] = 1 if record.get("is_manual_trade") else 0
    cur = conn.execute(
        f"""INSERT INTO {user_table('closed_trades')}
        (alert_id, ticker, company_name, index_name, currency, entry_price, qty, entry_at,
         exit_price, exit_at, forecast_entry_limit, forecast_target, forecast_stop,
         forecast_score, forecast_verdict, holding_days, gross_pnl, net_pnl, net_pct,
         is_manual_trade, closed_at)
        VALUES (:alert_id, :ticker, :company_name, :index_name, :currency, :entry_price, :qty, :entry_at,
                :exit_price, :exit_at, :forecast_entry_limit, :forecast_target, :forecast_stop,
                :forecast_score, :forecast_verdict, :holding_days, :gross_pnl, :net_pnl, :net_pct,
                :is_manual_trade, :closed_at)""",
        record,
    )
    conn.commit()
    return cur.lastrowid


def get_closed_trades(conn: sqlite3.Connection) -> list[dict]:
    """כל העסקאות הסגורות (מכירות בפועל), מהחדשה לישנה - היסטוריית הניסויים
    המעשיים שלך מול השוק, לשימוש בטאב 'היסטוריית עסקאות'."""
    cur = conn.execute(f"SELECT * FROM {user_table('closed_trades')} ORDER BY exit_at DESC, id DESC")
    columns = [c[0] for c in cur.description]
    from .names import fix_name
    rows = [dict(zip(columns, row)) for row in cur.fetchall()]
    for r in rows:
        if "company_name" in r:
            r["company_name"] = fix_name(r["company_name"])
    return rows


def get_closed_trades_on_date(conn: sqlite3.Connection, date_iso: str) -> list[dict]:
    """עסקאות שנסגרו (מכירה בפועל) ביום מסוים - exit_at הוא תאריך+שעה מלאים,
    אז משווים רק את קידומת התאריך (10 התווים הראשונים, YYYY-MM-DD). לשימוש
    בסיכום היומי: לציין מכירות של אותו יום, לא רק אחזקות עדיין פתוחות."""
    cur = conn.execute(
        f"SELECT * FROM {user_table('closed_trades')} WHERE substr(exit_at, 1, 10) = ? ORDER BY exit_at DESC",
        (date_iso,),
    )
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def unmark_as_bought(conn: sqlite3.Connection, alert_id: int) -> None:
    if is_split():  # מחיקת ה-position; מצב ההתראות של האחזקה מתנקה ע"י הסורק (sync_holding_state), לא כאן
        conn.execute("DELETE FROM user.positions WHERE alert_id = ?", (alert_id,))
        conn.commit()
        return
    conn.execute(
        "UPDATE alerts SET bought = 0, actual_entry_price = NULL, actual_qty = NULL, bought_at = NULL, "
        "last_gain_alert_pct = NULL, stop_alert_active = 0, holding_stop_price = NULL WHERE id = ?",
        (alert_id,),
    )
    conn.commit()


def update_stop_alert(conn: sqlite3.Connection, alert_id: int, active: bool) -> None:
    if is_split():
        _upsert_holding_state(conn, alert_id, stop_alert_active=1 if active else 0)
        return
    conn.execute("UPDATE alerts SET stop_alert_active = ? WHERE id = ?", (1 if active else 0, alert_id))
    conn.commit()


def record_own_close(conn: sqlite3.Connection, ticker: str, close_date: str, close_price: float) -> None:
    """שומר סגירה יומית שנתפסה בעצמנו - ממחיר חי (fetch_current_price, אמין
    ולא תלוי ב-yf.download בבת אחת) שנשלף *אחרי* שהמסחר נסגר בפועל. מקור אמת
    עצמאי לגמרי מ-fetch_universe_daily_changes, כדי שלא נהיה תלויים בפער
    נתונים של yfinance לעמודת prev_close (נמצא בפועל 23.9.2026: פער בן 6
    ימים רצופים בנתוני הסגירה היומית של yfinance לת"א, בזמן שהמחיר החי
    per-ticker היה תקין לגמרי) - ברגע שיש לנו רישום עצמי של כמה ימים, אנחנו
    כבר לא צריכים את yfinance בשביל 'הסגירה הקודמת', רק בשביל המחיר החי."""
    conn.execute(
        "INSERT INTO own_daily_closes (ticker, close_date, close_price, recorded_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(ticker, close_date) DO UPDATE SET close_price = excluded.close_price, recorded_at = excluded.recorded_at",
        (ticker, close_date, close_price, dt.datetime.now().isoformat(timespec="seconds")),
    )
    conn.commit()


def get_last_own_close_before(conn: sqlite3.Connection, ticker: str, before_date: str) -> tuple[str, float] | None:
    """הסגירה העצמאית האחרונה שנרשמה לפני before_date (ISO, YYYY-MM-DD) -
    ר' record_own_close. מחזיר (close_date, close_price) או None אם אין כלום."""
    cur = conn.execute(
        "SELECT close_date, close_price FROM own_daily_closes WHERE ticker = ? AND close_date < ? "
        "ORDER BY close_date DESC LIMIT 1",
        (ticker, before_date),
    )
    row = cur.fetchone()
    return (row[0], row[1]) if row else None


def _upsert_holding_state(conn: sqlite3.Connection, alert_id: int, **fields) -> None:
    """כותב הסורק בלבד (פריסת split): מעדכן עמודה בודדת (או כמה) ב-holding_state, ויוצר שורה אם אין."""
    conn.execute("INSERT OR IGNORE INTO main.holding_state (alert_id) VALUES (?)", (alert_id,))
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE main.holding_state SET {sets} WHERE alert_id = ?", [*fields.values(), alert_id])
    conn.commit()


def sync_holding_state(conn: sqlite3.Connection) -> dict:
    """פריסת split, נקרא ע"י הסורק בסוף כל סבב: מוחק שורות holding_state שאין להן position (אחזקה שנמכרה/בוטלה - כך המצב
    הישן לא נשאר), ומוסיף שורה ריקה לכל position חדש. ב-legacy אין מה לסנכרן."""
    if not is_split():
        return {"removed": 0, "added": 0}
    removed = conn.execute(
        "DELETE FROM main.holding_state WHERE alert_id NOT IN (SELECT alert_id FROM user.positions)").rowcount
    added = conn.execute(
        "INSERT OR IGNORE INTO main.holding_state (alert_id) SELECT alert_id FROM user.positions").rowcount
    conn.commit()
    return {"removed": removed, "added": added}


def alerts_target_pct_sql(conn: sqlite3.Connection, prefix: str = "") -> str:
    """ביטוי SELECT לעמודת alerts.target_pct (היעד האישי), או NULL כשהעמודה עוד לא קיימת (מסד שלא עבר מיגרציה)."""
    has = any(r[1] == "target_pct" for r in conn.execute("PRAGMA main.table_info(alerts)"))
    return f"{prefix}target_pct" if has else "NULL"


def get_bought_holdings(conn: sqlite3.Connection) -> list[dict]:
    """כל האחזקות המסומנות כ'נקנו בפועל' - לשימוש בבדיקת עלייה מהכניסה שלך."""
    if is_split():
        cur = conn.execute(
            "SELECT a.id, a.ticker, a.company_name, a.index_name, p.entry_price AS actual_entry_price, p.qty AS actual_qty, "
            "hs.last_gain_alert_pct, p.bought_at, COALESCE(hs.stop_alert_active, 0) AS stop_alert_active, "
            "p.stop_price AS holding_stop_price, a.target_base, " + alerts_target_pct_sql(conn, "a.") + " AS target_pct, COALESCE(hs.target_alert_active, 0) AS target_alert_active, "
            "p.is_manual AS is_manual_trade, COALESCE(hs.hold_alert_sent, 0) AS hold_alert_sent "
            "FROM user.positions p JOIN alerts a ON a.id = p.alert_id "
            "LEFT JOIN main.holding_state hs ON hs.alert_id = p.alert_id ORDER BY a.id"
        )
        columns = [c[0] for c in cur.description]
        return [dict(zip(columns, row)) for row in cur.fetchall()]
    cur = conn.execute(
        "SELECT id, ticker, company_name, index_name, actual_entry_price, actual_qty, "
        "last_gain_alert_pct, bought_at, stop_alert_active, holding_stop_price, target_base, " + alerts_target_pct_sql(conn) + " AS target_pct, "
        "target_alert_active, is_manual_trade, hold_alert_sent "
        "FROM alerts WHERE bought = 1"
    )
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def update_gain_alert(conn: sqlite3.Connection, alert_id: int, gain_pct: float) -> None:
    if is_split():
        _upsert_holding_state(conn, alert_id, last_gain_alert_pct=gain_pct)
        return
    conn.execute("UPDATE alerts SET last_gain_alert_pct = ? WHERE id = ?", (gain_pct, alert_id))
    conn.commit()


def update_target_alert(conn: sqlite3.Connection, alert_id: int, active: bool) -> None:
    if is_split():
        _upsert_holding_state(conn, alert_id, target_alert_active=1 if active else 0)
        return
    conn.execute("UPDATE alerts SET target_alert_active = ? WHERE id = ?", (1 if active else 0, alert_id))
    conn.commit()


def record_scan_quality(conn: sqlite3.Connection, scan_date: str, scan_ts: str, index_name: str,
                        total: int, stale: int, thin: int) -> None:
    """שורה לכל סריקה לכל מדד: כמה מניות נסרקו וכמה נפסלו כנתון ישן / מחיר דל - לתקציר איכות הנתונים היומי
    (13.10.2026). נשמרים 30 ימים אחרונים בלבד, כדי שהקובץ לא יגדל."""
    conn.execute(
        "INSERT INTO scan_quality (scan_date, scan_ts, index_name, total, stale, thin) VALUES (?, ?, ?, ?, ?, ?)",
        (scan_date, scan_ts, index_name, total, stale, thin),
    )
    conn.execute("DELETE FROM scan_quality WHERE scan_date < date('now', '-30 day')")
    conn.commit()


def record_scan_diag(conn: sqlite3.Connection, ts: str, index_name: str | None, stage: str, message: str) -> None:
    """שורת אבחון כשסבב סריקה נכשל בשקט (17.10.2026: אין נתונים בענן מאז 15.10, בלי שום עקבות ב-DB). נשמרים 3 ימים אחרונים בלבד."""
    conn.execute("INSERT INTO scan_diag (ts, index_name, stage, message) VALUES (?, ?, ?, ?)", (ts, index_name, stage, (message or "")[:1500]))
    conn.execute("DELETE FROM scan_diag WHERE ts < datetime('now', '-3 day')")
    conn.commit()


def update_hold_alert(conn: sqlite3.Connection, alert_id: int, sent: bool = True) -> None:
    if is_split():
        _upsert_holding_state(conn, alert_id, hold_alert_sent=1 if sent else 0)
        return
    conn.execute("UPDATE alerts SET hold_alert_sent = ? WHERE id = ?", (1 if sent else 0, alert_id))
    conn.commit()


def get_watch_candidate(conn: sqlite3.Connection, ticker: str, index_name: str, watch_date: str) -> bool:
    """האם הטיקר כבר נראה באזור האזהרה (קרוב לסף הירידה) בסריקה קודמת היום -
    משמש לאימות ירידה: לא מתריעים על חציית סף בסריקה הראשונה שבה היא נראית,
    רק אם היא נמשכת גם בסריקה שאחריה (ר' _scan_one_index)."""
    row = conn.execute(
        "SELECT 1 FROM drop_candidates WHERE ticker = ? AND index_name = ? AND watch_date = ?",
        (ticker, index_name, watch_date),
    ).fetchone()
    return row is not None


def upsert_watch_candidate(conn: sqlite3.Connection, ticker: str, index_name: str, watch_date: str, pct_change: float) -> None:
    conn.execute(
        """INSERT INTO drop_candidates (ticker, index_name, watch_date, best_pct_change)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(ticker, index_name, watch_date)
           DO UPDATE SET best_pct_change = MIN(best_pct_change, excluded.best_pct_change)""",
        (ticker, index_name, watch_date, pct_change),
    )
    conn.commit()


def get_pending_reversal_watches(conn: sqlite3.Connection, scan_date: str) -> list[dict]:
    """כל התראות הירידה שנשלחו היום ועדיין לא הופקה עבורן התראת היפוך - נבדקות
    כל סבב סריקה אם המחיר התאושש מספיק מהשפל שנרשם מאז ההתראה."""
    cur = conn.execute(
        "SELECT id, ticker, company_name, index_name, pct_change, scan_ts, "
        "entry_limit, target_base, stop_loss, intraday_recovery_pct, reversal_low_price "
        "FROM alerts WHERE scan_date = ? AND reversal_alert_sent = 0 AND reversal_expired = 0",
        (scan_date,),
    )
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def update_reversal_low(conn: sqlite3.Connection, alert_id: int, low_price: float) -> None:
    conn.execute("UPDATE alerts SET reversal_low_price = ? WHERE id = ?", (low_price, alert_id))
    conn.commit()


def mark_reversal_alert_sent(conn: sqlite3.Connection, alert_id: int) -> None:
    conn.execute("UPDATE alerts SET reversal_alert_sent = 1 WHERE id = ?", (alert_id,))
    conn.commit()


def mark_reversal_expired(conn: sqlite3.Connection, alert_id: int) -> None:
    """מפסיק לעקוב אחרי היפוך בלי לשלוח התראה - כשעבר יותר מדי זמן מההתראה
    המקורית (ר' reversal_max_age_hours). קפיצה מאוחרת מדי כבר לא אומרת הרבה
    על ההתראה המקורית עצמה, ר' הביקורת של GPT על 'Time Decay'."""
    conn.execute("UPDATE alerts SET reversal_expired = 1 WHERE id = ?", (alert_id,))
    conn.commit()


def get_last_heartbeat(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT last_scan_ts FROM scan_heartbeat WHERE id = 1").fetchone()
    return row[0] if row else None


def record_heartbeat(conn: sqlite3.Connection, ts: str) -> None:
    conn.execute(
        "INSERT INTO scan_heartbeat (id, last_scan_ts) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET last_scan_ts = excluded.last_scan_ts",
        (ts,),
    )
    conn.commit()


def signal_already_logged(conn: sqlite3.Connection, ticker: str, scan_date: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM signal_log WHERE ticker = ? AND scan_date = ?", (ticker, scan_date)
    ).fetchone()
    return row is not None


def log_signal(conn: sqlite3.Connection, record: dict) -> None:
    """שומר פרופיל מלא (כל הגורמים הגולמיים + הניקוד) של כל מניה שמראה ירידה
    משמעותית - גם אם לא נשלחה עליה התראה בפועל. INSERT OR IGNORE כי הדדופ
    האמיתי (פעם ביום לכל טיקר) כבר נבדק לפני קריאה לפונקציה הזו
    (store.signal_already_logged) - ה-IGNORE כאן רק הגנה נוספת מפני race
    בין שני מדדים שסורקים את אותו טיקר (למשל אם טיקר מופיע בטעות בשני קבצי
    הרכיבים)."""
    conn.execute(
        """INSERT OR IGNORE INTO signal_log
        (scan_date, scan_ts, ticker, company_name, index_name, pct_change, last_close, was_alerted,
         zscore, rsi, volume_ratio, vix_level, intraday_recovery_pct, residual_drop_pct, dist_from_ma50_pct,
         market_regime, overreaction_score, quality_score, quality_tier, rebound_tier)
        VALUES (:scan_date, :scan_ts, :ticker, :company_name, :index_name, :pct_change, :last_close, :was_alerted,
                :zscore, :rsi, :volume_ratio, :vix_level, :intraday_recovery_pct, :residual_drop_pct, :dist_from_ma50_pct,
                :market_regime, :overreaction_score, :quality_score, :quality_tier, :rebound_tier)""",
        record,
    )
    conn.commit()


def get_unresolved_signals(conn: sqlite3.Connection, older_than_days: int = 10) -> list[dict]:
    """אותות שעברו לפחות older_than_days ימים מאז שנרשמו ועדיין לא חושבה
    התוצאה שלהם (המחיר בהמשך הגיע ליעד/לסטופ/לא הוכרע) - ר' resolve_signal_outcomes.py."""
    cutoff = (dt.date.today() - dt.timedelta(days=older_than_days)).isoformat()
    cur = conn.execute(
        "SELECT * FROM signal_log WHERE outcome_resolved = 0 AND scan_date <= ?",
        (cutoff,),
    )
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def mark_signal_resolved(conn: sqlite3.Connection, signal_id: int, outcome_json: str) -> None:
    conn.execute(
        "UPDATE signal_log SET outcome_resolved = 1, outcome_json = ? WHERE id = ?",
        (outcome_json, signal_id),
    )
    conn.commit()


def get_alert_pct_for_close_date(conn: sqlite3.Connection, ticker: str, last_close_date: str) -> float | None:
    """שינוי האחוז של ההתראה האחרונה שכבר נשלחה עבור טיקר זה על בסיס אותו
    last_close_date בדיוק - בלי קשר ל-scan_date (יום הסריקה בפועל). קיים כי
    מקור הנתונים לפעמים לא מתעדכן כמה ימים ברציפות (למשל מניית ת"א שנפתח יום
    מסחר חדש אבל מקור הנתונים עדיין מציג את סגירת אתמול) - בלי הבדיקה הזו,
    כל סבב סריקה ביום חדש היה שולח שוב "התראה חדשה" על אותה ירידה בדיוק
    שכבר נשלחה, כי scan_date השתנה גם כשה'נתון' עצמו לא באמת השתנה."""
    cur = conn.execute(
        "SELECT pct_change FROM alerts WHERE ticker = ? AND last_close_date = ? "
        "ORDER BY scan_ts DESC LIMIT 1",
        (ticker, last_close_date),
    )
    row = cur.fetchone()
    return row[0] if row else None


def save_alert(conn: sqlite3.Connection, record: dict) -> int:
    """שומר/מעדכן התראה. אם כבר קיימת שורה לאותו (scan_date, ticker) - מעדכן רק
    את שדות התוכן (כדי לתמוך בהתראה חוזרת כשהירידה מחמירה), ולא נוגע ב-
    telegram_message_id/bought/actual_entry_price וכו' שנקבעו קודם, כדי לא לאבד
    אותם (INSERT OR REPLACE היה מוחק את כל השורה כולל את השדות האלה)."""
    existing = conn.execute(
        "SELECT id FROM alerts WHERE scan_date = ? AND ticker = ?", (record["scan_date"], record["ticker"])
    ).fetchone()
    if existing:
        alert_id = existing[0]
        conn.execute(
            """UPDATE alerts SET
                scan_ts=:scan_ts, company_name=:company_name, index_name=:index_name, pct_change=:pct_change,
                last_close=:last_close, prev_close=:prev_close, reason_text=:reason_text,
                reasons_json=:reasons_json, headlines_json=:headlines_json,
                overreaction_verdict=:overreaction_verdict, overreaction_score=:overreaction_score,
                entry_limit=:entry_limit, target_base=:target_base, stop_loss=:stop_loss,
                net_result_json=:net_result_json, sector=:sector,
                quality_tier=:quality_tier, quality_score=:quality_score,
                quality_flags_json=:quality_flags_json, rebound_tier=:rebound_tier,
                last_close_date=:last_close_date,
                zscore=:zscore, rsi=:rsi, volume_ratio=:volume_ratio, vix_level=:vix_level,
                intraday_recovery_pct=:intraday_recovery_pct, market_regime=:market_regime,
                reversal_low_price=:reversal_low_price, reversal_alert_sent=:reversal_alert_sent,
                residual_drop_pct=:residual_drop_pct, dist_from_ma50_pct=:dist_from_ma50_pct,
                day_low_price=:day_low_price, expected_max_drop_pct=:expected_max_drop_pct,
                target_pct=:target_pct
               WHERE id = :id""",
            {**record, "id": alert_id},
        )
        conn.commit()
        return alert_id

    cur = conn.execute(
        """INSERT INTO alerts
        (scan_date, scan_ts, ticker, company_name, index_name, pct_change, last_close, prev_close,
         reason_text, reasons_json, headlines_json, overreaction_verdict, overreaction_score,
         entry_limit, target_base, stop_loss, net_result_json, sector,
         quality_tier, quality_score, quality_flags_json, rebound_tier, last_close_date,
         zscore, rsi, volume_ratio, vix_level, intraday_recovery_pct, market_regime,
         reversal_low_price, reversal_alert_sent, residual_drop_pct, dist_from_ma50_pct, day_low_price, expected_max_drop_pct, target_pct)
        VALUES (:scan_date, :scan_ts, :ticker, :company_name, :index_name, :pct_change, :last_close, :prev_close,
                :reason_text, :reasons_json, :headlines_json, :overreaction_verdict, :overreaction_score,
                :entry_limit, :target_base, :stop_loss, :net_result_json, :sector,
                :quality_tier, :quality_score, :quality_flags_json, :rebound_tier, :last_close_date,
                :zscore, :rsi, :volume_ratio, :vix_level, :intraday_recovery_pct, :market_regime,
                :reversal_low_price, :reversal_alert_sent, :residual_drop_pct, :dist_from_ma50_pct, :day_low_price, :expected_max_drop_pct, :target_pct)""",
        record,
    )
    conn.commit()
    return cur.lastrowid


def excluded_alert_ids() -> list[int]:
    import csv, os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "excluded_alert_ids.csv")
    try:
        with open(path, encoding="utf-8", newline="") as f:
            return [int(r["alert_id"]) for r in csv.DictReader(f)]
    except (OSError, ValueError, KeyError):
        return []


# ---------------------------------------------------------------------------
# נקודת גישה אחת לקריאת התראות (שלב 1 בתוכנית פיצול ה-DB, ר' DB_SPLIT_PLAN.md).
# כל קריאה של טבלת alerts (כולל עמודות המשתמש: ALERT_USER_COLS) עוברת כאן ולא ב-SQL מפוזר בקבצים אחרים - כך שבשלב 3
# אפשר להחליף את המימוש (עמודות המשתמש יגיעו מ-positions ב-user.db) בלי לגעת בקוראים. כרגע המימוש זהה בדיוק ל-SQL הקודם.
# ---------------------------------------------------------------------------
ALERT_USER_COLS = (
    "bought", "actual_entry_price", "actual_qty", "bought_at", "holding_stop_price", "is_manual_trade",
)


_SPLIT_COL_EXPR = {
    "bought": "(CASE WHEN p.alert_id IS NOT NULL THEN 1 ELSE 0 END)",
    "actual_entry_price": "p.entry_price",
    "actual_qty": "p.qty",
    "bought_at": "p.bought_at",
    "holding_stop_price": "p.stop_price",
    "is_manual_trade": "COALESCE(p.is_manual, f.is_manual, 0)",
    "last_gain_alert_pct": "hs.last_gain_alert_pct",
    "stop_alert_active": "COALESCE(hs.stop_alert_active, 0)",
    "target_alert_active": "COALESCE(hs.target_alert_active, 0)",
    "hold_alert_sent": "COALESCE(hs.hold_alert_sent, 0)",
}
_SPLIT_FROM = (
    "alerts a LEFT JOIN user.positions p ON p.alert_id = a.id LEFT JOIN user.alert_flags f ON f.alert_id = a.id "
    "LEFT JOIN main.holding_state hs ON hs.alert_id = a.id"
)


def _alerts_select_sql(conn: sqlite3.Connection, columns, where: str, order: str) -> str:
    if is_split():
        names = ([r[1] for r in conn.execute("PRAGMA main.table_info(alerts)")] if columns in (None, "*") else list(columns))
        cols = ", ".join(f"{_SPLIT_COL_EXPR.get(c, 'a.' + c)} AS {c}" for c in names)
        sql = f"SELECT {cols} FROM {_SPLIT_FROM}"
    else:
        cols = "*" if columns in (None, "*") else ", ".join(columns)
        sql = f"SELECT {cols} FROM alerts"
    if where:
        sql += f" WHERE {where}"
    if order:
        sql += f" ORDER BY {order}"
    return sql


def read_alerts_df(conn: sqlite3.Connection, columns="*", where: str = "", params: tuple = (), order: str = "") -> pd.DataFrame:
    """alerts כ-DataFrame. columns: "*" או רשימת עמודות; where/order: ביטוי SQL (בלי המילים WHERE/ORDER BY)."""
    return pd.read_sql_query(_alerts_select_sql(conn, columns, where, order), conn, params=params)


def read_alerts_rows(conn: sqlite3.Connection, columns, where: str = "", params: tuple = (), order: str = "") -> list[tuple]:
    """alerts כרשימת tuple-ים, לפי סדר העמודות שהתבקש."""
    return conn.execute(_alerts_select_sql(conn, columns, where, order), params).fetchall()


def exclusion_clause() -> str:
    """ "AND id NOT IN (...)" להחרגת התראות שתוקנו בדיעבד (data/excluded_alert_ids.csv) -
    לא היו ירידות אמיתיות (בסיס prev_close פער), ולכן אסור שיזינו סטטיסטיקות
    אסטרטגיה. קובץ נפרד ולא עמודה ב-alerts: ה-DB משותף עם הענן ומתמזג ברמת עמודה."""
    ids = excluded_alert_ids()
    return f" AND id NOT IN ({','.join(map(str, ids))})" if ids else ""


def snapshot_alert(conn: sqlite3.Connection, scan_date: str, ticker: str) -> dict | None:
    """תמונת מצב של שורת ההתראה הקיימת (אם יש) לפני save_alert - כדי שאפשר יהיה
    להחזיר אותה אם שליחת הטלגרם נכשלה (ר' restore_alert)."""
    cur = conn.execute("SELECT * FROM alerts WHERE scan_date = ? AND ticker = ?", (scan_date, ticker))
    row = cur.fetchone()
    if row is None:
        return None
    return dict(zip([d[0] for d in cur.description], row))


def restore_alert(conn: sqlite3.Connection, scan_date: str, ticker: str, snapshot: dict | None) -> None:
    """מבטל את save_alert: שורה שלא הייתה קיימת - נמחקת; שורה שהייתה - חוזרת בדיוק
    למצבה הקודם. נקרא כששליחת הטלגרם נכשלה, כדי שהדדופ ('כבר שלחנו היום') לא יחסום
    ניסיון חוזר בסריקה הבאה והתראה אמיתית לא תאבד בשקט (5.10.2026)."""
    if snapshot is None:
        conn.execute("DELETE FROM alerts WHERE scan_date = ? AND ticker = ?", (scan_date, ticker))
    else:
        cols = [c for c in snapshot if c != "id"]
        conn.execute(
            f"UPDATE alerts SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?",
            [snapshot[c] for c in cols] + [snapshot["id"]],
        )
    conn.commit()


def update_telegram_message_id(conn: sqlite3.Connection, alert_id: int, message_id: int) -> None:
    conn.execute("UPDATE alerts SET telegram_message_id = ? WHERE id = ?", (message_id, alert_id))
    conn.commit()


def count_todays_sector_alerts(conn: sqlite3.Connection, sector: str, scan_date: str, exclude_ticker: str) -> int:
    """כמה טיקרים שונים (לא כולל exclude_ticker) כבר קיבלו התראה היום מאותו סקטור -
    לזיהוי ריכוז סקטוריאלי (כמה מניות מאותו ענף נופלות באותו יום, כנראה אירוע רחב אחד)."""
    if not sector:
        return 0
    cur = conn.execute(
        "SELECT COUNT(DISTINCT ticker) FROM alerts WHERE sector = ? AND scan_date = ? AND ticker != ?",
        (sector, scan_date, exclude_ticker),
    )
    return cur.fetchone()[0]


def update_outcomes(conn: sqlite3.Connection, id_outcome_pairs: list[tuple[int, str]]) -> None:
    """מעדכן את עמודת outcome עבור רשימת (id, outcome) - נקרא אחרי הרצת backtest,
    כדי לשמור תוצאות מחושבות לשימוש חוזר מהיר (למשל בטרק-רקורד להתראות עתידיות)."""
    conn.executemany("UPDATE alerts SET outcome = ? WHERE id = ?", [(o, i) for i, o in id_outcome_pairs])
    conn.commit()


def get_ticker_track_record(conn: sqlite3.Connection, ticker: str, exclude_id: int | None = None) -> dict:
    """סטטיסטיקת הצלחה היסטורית עבור טיקר נתון, מבוססת על outcome-ים שכבר חושבו
    ונשמרו (ראו update_outcomes) - לא מבצע קריאות רשת, מהיר לשימוש בזמן סריקה חיה."""
    query = "SELECT outcome FROM alerts WHERE ticker = ? AND outcome IN ('hit_target', 'hit_stop', 'neither')"
    params = [ticker]
    if exclude_id is not None:
        query += " AND id != ?"
        params.append(exclude_id)
    rows = [r[0] for r in conn.execute(query, params).fetchall()]
    hit_target = rows.count("hit_target")
    return {"total_decided": len(rows), "hit_target": hit_target}


def add_price_alert(
    conn: sqlite3.Connection, ticker: str, company_name: str | None, index_name: str,
    target_price: float, direction: str,
) -> int:
    """יוצר התראת מחיר ידנית - direction הוא 'above' (מעל) או 'below' (מתחת).
    נבדקת ע"י הסורק בכל סבב (ראו scanner.check_price_alerts), לא רק בזמן קנייה/
    מכירה כמו יתר ההתראות - זו התראה על מחיר-יעד שאתה קובע בעצמך, לא קשורה
    לירידה חדה או לאחזקה קיימת."""
    if is_split():
        cur = conn.execute(
            "INSERT INTO user.price_alerts (ticker, company_name, index_name, target_price, direction, created_at, cancelled) "
            "VALUES (?, ?, ?, ?, ?, ?, 0)",
            (ticker, company_name, index_name, target_price, direction, dt.datetime.now().isoformat(timespec="seconds")),
        )
        conn.commit()
        return cur.lastrowid
    cur = conn.execute(
        "INSERT INTO price_alerts (ticker, company_name, index_name, target_price, direction, created_at, active) "
        "VALUES (?, ?, ?, ?, ?, ?, 1)",
        (ticker, company_name, index_name, target_price, direction, dt.datetime.now().isoformat(timespec="seconds")),
    )
    conn.commit()
    return cur.lastrowid


def get_active_price_alerts(conn: sqlite3.Connection) -> list[dict]:
    if is_split():  # פעילה = לא בוטלה ע"י המשתמש ועוד לא הופעלה ע"י הסורק
        cur = conn.execute(
            "SELECT id, ticker, company_name, index_name, target_price, direction, created_at "
            "FROM user.price_alerts WHERE cancelled = 0 AND id NOT IN (SELECT price_alert_id FROM price_alert_triggers) "
            "ORDER BY created_at DESC"
        )
    else:
        cur = conn.execute(
            "SELECT id, ticker, company_name, index_name, target_price, direction, created_at "
            "FROM price_alerts WHERE active = 1 ORDER BY created_at DESC"
        )
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def deactivate_price_alert(conn: sqlite3.Connection, alert_id: int, triggered: bool = False) -> None:
    """מסמן התראת מחיר כלא-פעילה - triggered=True כשהיא נורתה בפועל (נשמר תאריך
    ההפעלה לתיעוד), triggered=False כשהמשתמש פשוט ביטל אותה ידנית."""
    if is_split():
        if triggered:  # הפעלה: כותב הסורק (טבלה בצד הסורק); ביטול: כותב המשתמש (user.db)
            conn.execute(
                "INSERT OR REPLACE INTO main.price_alert_triggers (price_alert_id, triggered_at) VALUES (?, ?)",
                (alert_id, dt.datetime.now().isoformat(timespec="seconds")),
            )
        else:
            conn.execute("UPDATE user.price_alerts SET cancelled = 1 WHERE id = ?", (alert_id,))
        conn.commit()
        return
    if triggered:
        conn.execute(
            "UPDATE price_alerts SET active = 0, triggered_at = ? WHERE id = ?",
            (dt.datetime.now().isoformat(timespec="seconds"), alert_id),
        )
    else:
        conn.execute("UPDATE price_alerts SET active = 0 WHERE id = ?", (alert_id,))
    conn.commit()


def add_watchlist_item(
    conn: sqlite3.Connection, ticker: str, company_name: str | None, index_name: str, entry_price: float,
) -> int:
    """מוסיף מניה למעקב - entry_price הוא מחיר "קנייה" היפותטי (מחיר נוכחי
    ברגע ההוספה) לצורך צפייה בביצועים, לא קנייה אמיתית - אין כמות/עמלות/
    סטופ/יעד כמו באחזקות בפועל."""
    cur = conn.execute(
        f"INSERT INTO {user_table('watchlist')} (ticker, company_name, index_name, entry_price, added_at) VALUES (?, ?, ?, ?, ?)",
        (ticker, company_name, index_name, entry_price, dt.datetime.now().isoformat(timespec="seconds")),
    )
    conn.commit()
    return cur.lastrowid


def get_watchlist(conn: sqlite3.Connection) -> list[dict]:
    cur = conn.execute(
        f"SELECT id, ticker, company_name, index_name, entry_price, added_at FROM {user_table('watchlist')} ORDER BY added_at DESC"
    )
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def remove_watchlist_item(conn: sqlite3.Connection, item_id: int) -> None:
    conn.execute(f"DELETE FROM {user_table('watchlist')} WHERE id = ?", (item_id,))
    conn.commit()


def build_record(scan_date: str, ticker: str, company_name: str | None, index_name: str,
                  row: dict, analysis, trade_idea, net_results: dict,
                  expected_max_drop_pct: float | None = None) -> dict:
    return {
        "scan_date": scan_date,
        "scan_ts": israel_now().isoformat(timespec="seconds"),
        "ticker": ticker,
        "company_name": company_name or "",
        "index_name": index_name,
        "pct_change": row["pct_change"],
        "last_close": row["last_close"],
        "prev_close": row["prev_close"],
        "reason_text": analysis.reason_text,
        "reasons_json": json.dumps(analysis.reasons, ensure_ascii=False),
        "headlines_json": json.dumps(analysis.headlines, ensure_ascii=False, default=str),
        "overreaction_verdict": analysis.overreaction_verdict,
        "overreaction_score": analysis.overreaction_score,
        "entry_limit": trade_idea.entry_limit,
        "target_base": trade_idea.target_base,
        "target_pct": trade_idea.target_pct,
        "stop_loss": trade_idea.stop_loss,
        "net_result_json": json.dumps(net_results, ensure_ascii=False, default=lambda o: o.__dict__),
        "sector": analysis.sector,
        "quality_tier": analysis.quality.tier if analysis.quality else None,
        "quality_score": analysis.quality.score if analysis.quality else None,
        "quality_flags_json": json.dumps(analysis.quality.flags, ensure_ascii=False) if analysis.quality else None,
        "rebound_tier": analysis.rebound_tier,
        "last_close_date": row.get("last_close_date").isoformat() if row.get("last_close_date") else None,
        # הגורמים הגולמיים שמרכיבים את overreaction_score (ר' analysis._score_overreaction) -
        # רק הציון הסופי המשוקלל נשמר עד עכשיו, לא הגורמים הבודדים, כך שאי אפשר
        # היה לבדוק בדיעבד אילו גורמים בפועל מנבאים הצלחה. שומרים את הגולמי (לא
        # את תת-הציון 0-100) כדי שאם נוסחת תת-הציון תשתנה בעתיד, אפשר יהיה עדיין
        # לחשב מחדש בעקביות על נתונים היסטוריים.
        "zscore": analysis.zscore,
        "rsi": analysis.rsi,
        "volume_ratio": analysis.volume_ratio,
        "vix_level": analysis.vix_level,
        "intraday_recovery_pct": analysis.intraday_recovery_pct,
        "residual_drop_pct": analysis.residual_drop_pct,
        "dist_from_ma50_pct": analysis.dist_from_ma50_pct,
        # שפל ההתייחסות למעקב אחר היפוך (ר' scanner.check_reversal_confirmations) -
        # מתחיל מהמחיר הנמוך ביותר שכבר ראינו היום (סגירה או שפל תוך-יומי, הנמוך
        # מביניהם), ומתעדכן כלפי מטה בכל סריקה עד שמזוהה קפיצה חזרה למעלה.
        "reversal_low_price": min(
            v for v in (row.get("last_close"), row.get("last_low")) if v is not None
        ) if (row.get("last_close") is not None or row.get("last_low") is not None) else None,
        "reversal_alert_sent": 0,
        # שפל היום של יום ההתראה עצמו (לא מתעדכן אח"כ, בניגוד ל-reversal_low_price
        # שממשיך לרדוף שפלים חדשים) - משמש לחשב רטרואקטיבית "כמה עוד ירדה המניה
        # מרגע ההתראה עד לשפל אותו יום", ומזה בונים את "צפי לירידה מקסימלית"
        # שמוצג בהתראות הבאות (ר' scanner._historical_expected_max_drop_pct).
        "day_low_price": row.get("last_low"),
        # החציון ההיסטורי כפי שהיה *באותו רגע* (ר' scanner._historical_expected_max_drop_pct) -
        # נשמר כדי שהדשבורד יוכל להציג את אותו מספר בדיוק שהופיע בהודעת הטלגרם,
        # ולא לחשב מחדש לפי החציון הנוכחי (שגדל עם הזמן וייתן מספר אחר בדיעבד).
        "expected_max_drop_pct": expected_max_drop_pct,
    }
