"""סכמות הפיצול של מסד הנתונים (DB_SPLIT_PLAN.md): נתוני הסורק ב-alerts.db, נתוני המשתמש ב-user.db.

  user.db        (כותב יחיד: פעולות המשתמש בדשבורד, המחשב המקומי של הבעלים; לבודק: user_tester.db)
    positions    אחת לכל אחזקה פתוחה (alert_id PK)
    alert_flags  alert_id -> is_manual, לכל התראה שסומנה כעסקה ידנית (גם כשהאחזקה כבר נסגרה) - לצורך החרגה מהבדיקה הקדימה
    closed_trades, watchlist, price_alerts (הגדרות בלבד), meta

  alerts.db      (כותב יחיד: הסורק בענן; אליו מחוברים גם holding_state ו-price_alert_triggers)
    holding_state(alert_id PK, last_gain_alert_pct, stop_alert_active, target_alert_active, hold_alert_sent) - רק לאחזקות פתוחות
    price_alert_triggers(price_alert_id PK, triggered_at)

המיגרציה מהפריסה הישנה (הכול ב-alerts.db) בוצעה ב-19.11.2026; הסרת עמודות/טבלאות ה-legacy ושאר קוד המעבר (migrate/verify/
install/rollback, db_merge) בוצעה ב-3.12.2026 - אין יותר דרך חזרה לפריסה הישנה מהקוד (גיבויים: תג pre-db-split-cutover-2026-11-19)."""

SCAN_STATE_SCHEMA = """
CREATE TABLE holding_state (
    alert_id INTEGER PRIMARY KEY,
    last_gain_alert_pct REAL,
    stop_alert_active INTEGER NOT NULL DEFAULT 0,
    target_alert_active INTEGER NOT NULL DEFAULT 0,
    hold_alert_sent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE price_alert_triggers (
    price_alert_id INTEGER PRIMARY KEY,
    triggered_at TEXT NOT NULL
);
"""


# יצירה לפי דרישה (IF NOT EXISTS) - כש-store.get_conn מתחבר בפריסת split: user.db כולל גם closed_trades ו-watchlist (בסכמה זהה ל-store.SCHEMA)
USER_DDL_IF_NOT_EXISTS = """
CREATE TABLE IF NOT EXISTS positions (
    alert_id INTEGER PRIMARY KEY, entry_price REAL NOT NULL, qty REAL NOT NULL, bought_at TEXT, stop_price REAL,
    is_manual INTEGER NOT NULL DEFAULT 0, target_pct REAL  -- יעד אישי של האחזקה באחוזים (3.12.2026); NULL = היעד של ההתראה
);
CREATE TABLE IF NOT EXISTS alert_flags (alert_id INTEGER PRIMARY KEY, is_manual INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS price_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT, company_name TEXT, index_name TEXT, target_price REAL, direction TEXT,
    created_at TEXT, cancelled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS closed_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, alert_id INTEGER, ticker TEXT NOT NULL, company_name TEXT, index_name TEXT, currency TEXT,
    entry_price REAL, qty REAL, entry_at TEXT, exit_price REAL, exit_at TEXT, forecast_entry_limit REAL, forecast_target REAL,
    forecast_stop REAL, forecast_score INTEGER, forecast_verdict TEXT, holding_days INTEGER, gross_pnl REAL, net_pnl REAL,
    net_pct REAL, is_manual_trade INTEGER DEFAULT 0, closed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS watchlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT NOT NULL, company_name TEXT, index_name TEXT, entry_price REAL NOT NULL,
    added_at TEXT NOT NULL
);
"""
SCAN_STATE_DDL_IF_NOT_EXISTS = SCAN_STATE_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ")

USER_TABLES = ("positions", "alert_flags", "price_alerts", "closed_trades", "watchlist")
