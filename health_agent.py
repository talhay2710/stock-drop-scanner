"""סוכן ניטור התשתית של DipRadar. מיועד לרוץ כל 5 דקות דרך Task Scheduler (setup_task_scheduler_health_agent.ps1), בלי Claude ובלי עלות.

עיקרון: בודק -> מתקן בפעולה צרה ובטוחה אם יש כזו -> בודק שוב בהרצה הבאה -> מודיע בטלגרם *רק* על מה שנשאר לא תקין (דורש שיחה).
תקלה שהתיקון פתר נרשמת רק ליומן (dipradar_health\\health_agent.log), בלי הודעה ובלי "הבעיה חלפה".

הפער העיקרי שהוא סוגר: התראת "הסריקה שותקת" שבתוך הסריקה נשלחת רק בדיעבד, אחרי שהסריקה חזרה לרוץ. אם cron-job.org מפסיק, שום
הודעה לא נשלחת. כאן הבדיקה חיצונית לסריקה (פעימה מ-origin/master).

מה שמותר לו בכתיבה (רשימה סגורה): הפעלה מחדש של StockDashboardLauncher, הפעלת scan.yml ב-GitHub (רק עם טוקן אופציונלי, ר' TOKEN_PATH),
וקבצי גיבוי/יומן/מצב בתיקיות שמחוץ לריפו. אסור לו לגעת ב-git של ה-working tree (פרט ל-fetch), בקוד, ב-DB (קריאה בלבד) ובקונפיג.
כל קריאה ל-DB היא mode=ro. ללא נגיעה בבודקים. ר' tests/test_health_agent.py.

הרצה ידנית: python health_agent.py --dry-run  (מדפיס תוצאות; בלי תיקון, שליחה, גיבוי וכתיבת מצב).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import logging
import logging.handlers
import os
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import requests

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

# מחוץ לריפו בכוונה: git/סנכרוני הענן לא יכולים לסחוב אותם ולא לדרוס אותם
DATA_DIR = os.path.join(os.path.dirname(ROOT), "dipradar_health")
BACKUP_DIR = os.path.join(os.path.dirname(ROOT), "dipradar_backups")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
LOG_PATH = os.path.join(DATA_DIR, "health_agent.log")
LOCK_PATH = os.path.join(DATA_DIR, "run.lock")
# אופציונלי: טוקן GitHub דק (fine-grained) עם הרשאת Actions:write בלבד על הריפו הזה. בלעדיו אין הפעלת סריקה אוטומטית - רק הודעה.
TOKEN_PATH = os.path.join(DATA_DIR, "dispatch_token.txt")

REPO = "talhay2710/stock-drop-scanner"
API = f"https://api.github.com/repos/{REPO}"
DASHBOARD_HEALTH_URL = "http://localhost:8501/_stcore/health"
WATCHED_TASKS = ("StockDashboardWatchdog", "StockDesktopNotifyWatcher")

HEARTBEAT_STALE_MIN = 20     # הסריקה רצה כל 5 דק' 24/7 (נבדק: 100 הרצות רצופות, פער מקסימלי 5.3 דק')
DISK_MIN_FREE_BYTES = 2 * 1024 ** 3
SIGNAL_LOG_MIN_RATIO = 0.15  # יום מסחר שהושלם עם פחות מ-15% מהחציון של 10 הימים שלפניו = חשוד (באג 86->0 ביום מ-22.9.2026)

# כמה הרצות רצופות (כל ~5 דק') תקלה צריכה להישאר לפני שמודיעים, אחרי שניסינו לתקן
NOTIFY_AFTER = {
    "scan_heartbeat": 2, "ci_scan": 1, "ci_keepawake": 1, "dashboard_local": 4, "signal_log": 1,
    "user_db_sync": 6, "db_integrity": 1, "tasks": 3, "calendar": 1, "disk": 1, "backup": 3,
}
REPEAT_HOURS = {"calendar": 72}   # ברירת מחדל 6 שעות
MAX_REPEATS = {"calendar": 2}     # ברירת מחדל 3 תזכורות אחרי ההודעה הראשונה; אחר כך שקט עד שהתקלה נעלמת ושבה
DEFAULT_REPEAT_HOURS = 6
DEFAULT_MAX_REPEATS = 3

FIX_COOLDOWN_MIN = {"dashboard_local": 20, "scan_heartbeat": 30}
FIX_MAX_PER_DAY = {"scan_heartbeat": 3, "dashboard_local": 6}

NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
logger = logging.getLogger("health_agent")


@dataclass
class Result:
    key: str
    title: str
    ok: bool
    detail: str = ""
    unknown: bool = False  # לא הצלחנו לבדוק (רשת/git): לא נחשב תקלה ולא איפוס


# ----------------------------- git (קריאה בלבד) -----------------------------

def _git(args: list[str], timeout: int = 40) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", ROOT] + args, capture_output=True, timeout=timeout, **NO_WINDOW)


def fetch_origin() -> bool:
    try:
        return _git(["fetch", "-q", "origin"]).returncode == 0
    except Exception:
        return False


@contextlib.contextmanager
def origin_db_copies(names=("alerts.db", "user.db")):
    """מחלץ עותקים זמניים של קובצי ה-DB מ-origin/master (git show, בלי לגעת ב-working tree). נותן {name: path|None}."""
    tmp = tempfile.mkdtemp(prefix="dipradar_health_")
    out: dict[str, str | None] = {}
    try:
        for n in names:
            try:
                r = _git(["show", f"origin/master:{n}"], timeout=60)
            except Exception:
                r = None
            if r is not None and r.returncode == 0 and r.stdout:
                p = os.path.join(tmp, n)
                with open(p, "wb") as f:
                    f.write(r.stdout)
                out[n] = p
            else:
                out[n] = None
        yield out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def ro_conn(path: str) -> sqlite3.Connection:
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)


# ----------------------------- בדיקות -----------------------------

def eval_heartbeat(age_min: float | None) -> Result:
    if age_min is None:
        return Result("scan_heartbeat", "פעימת הסריקה", False, "אין פעימת סריקה קריאה ב-origin")
    if age_min > HEARTBEAT_STALE_MIN:
        return Result("scan_heartbeat", "הסריקה בענן שקטה", False, f"אין סריקה חדשה כבר {age_min:.0f} דקות (בדרך כלל כל 5)")
    return Result("scan_heartbeat", "פעימת הסריקה", True)


def check_heartbeat(alerts_copy: str | None) -> Result:
    if not alerts_copy:
        return Result("scan_heartbeat", "פעימת הסריקה", True, "לא ניתן לקרוא מ-origin", unknown=True)
    from src import scan_status
    conn = ro_conn(alerts_copy)
    try:
        row = conn.execute("SELECT last_scan_ts FROM scan_heartbeat WHERE id = 1").fetchone()
    finally:
        conn.close()
    return eval_heartbeat(scan_status.age_minutes(row[0] if row else None))


def eval_runs(runs: list[dict], need: int, key: str, title: str) -> Result:
    """need הרצות שהושלמו ברצף, כולן לא הצליחו = תקלה. הרצות בתהליך/בתור לא נספרות."""
    done = [r for r in runs if r.get("status") == "completed"][:need]
    if len(done) < need:
        return Result(key, title, True)
    if all(r.get("conclusion") not in ("success", "skipped") for r in done):
        kinds = ",".join(sorted({str(r.get("conclusion")) for r in done}))
        return Result(key, title, False, f"{need} ההרצות האחרונות נכשלו ({kinds})")
    return Result(key, title, True)


def _gh_get(path: str, timeout: int = 15):
    return requests.get(f"{API}/{path}", headers={"Accept": "application/vnd.github+json", "User-Agent": "dipradar-health-agent"}, timeout=timeout)


def check_ci() -> list[Result]:
    out = []
    for key, wf, need, title in (("ci_scan", "scan.yml", 3, "הרצות הסריקה ב-GitHub"),
                                 ("ci_keepawake", "keep_dashboard_awake.yml", 2, "בדיקת האתר הציבורי (Keep Dashboard Awake)")):
        try:
            r = _gh_get(f"actions/workflows/{wf}/runs?per_page=6")
            if r.status_code != 200:
                out.append(Result(key, title, True, f"API {r.status_code}", unknown=True))
                continue
            out.append(eval_runs(r.json().get("workflow_runs", []), need, key, title))
        except Exception as e:
            out.append(Result(key, title, True, str(e), unknown=True))
    return out


def check_dashboard_local() -> Result:
    try:
        r = requests.get(DASHBOARD_HEALTH_URL, timeout=4)
        if r.status_code == 200:
            return Result("dashboard_local", "הדשבורד המקומי", True)
        return Result("dashboard_local", "הדשבורד המקומי", False, f"פורט 8501 החזיר {r.status_code}")
    except Exception:
        return Result("dashboard_local", "הדשבורד המקומי", False, "פורט 8501 לא עונה")


def eval_signal_log(counts: dict[str, int], today: dt.date, now_hour: int, is_td) -> Result:
    days, d = [], today - dt.timedelta(days=1)
    while len(days) < 11 and (today - d).days <= 40:
        if is_td(d):
            days.append(d)
        d -= dt.timedelta(days=1)
    if days:
        last = days[0]
        n = counts.get(last.isoformat(), 0)
        prev = [counts.get(x.isoformat(), 0) for x in days[1:11]]
        med = statistics.median(prev) if len(prev) >= 5 else None
        if n == 0:
            return Result("signal_log", "תיעוד אותות (signal_log)", False, f"אין אף רשומה ביום המסחר {last.isoformat()}")
        if med and n < SIGNAL_LOG_MIN_RATIO * med:
            return Result("signal_log", "תיעוד אותות (signal_log)", False,
                          f"ביום המסחר {last.isoformat()} רק {n} רשומות מול חציון {med:.0f}")
    if is_td(today) and now_hour >= 13 and counts.get(today.isoformat(), 0) == 0:
        return Result("signal_log", "תיעוד אותות (signal_log)", False, f"אין אף רשומה היום ({today.isoformat()}) אחרי 13:00")
    return Result("signal_log", "תיעוד אותות (signal_log)", True)


def check_signal_log(alerts_copy: str | None) -> Result:
    if not alerts_copy:
        return Result("signal_log", "תיעוד אותות (signal_log)", True, "לא ניתן לקרוא מ-origin", unknown=True)
    from src import market_hours
    today = market_hours.israel_today()
    conn = ro_conn(alerts_copy)
    try:
        rows = conn.execute("SELECT scan_date, COUNT(*) FROM signal_log WHERE scan_date >= ? GROUP BY scan_date",
                            ((today - dt.timedelta(days=45)).isoformat(),)).fetchall()
    finally:
        conn.close()
    return eval_signal_log(dict(rows), today, market_hours.israel_now().hour, lambda d: market_hours.is_trading_day("IL", d))


USER_TABLES = ("positions", "closed_trades", "watchlist", "price_alerts")


def user_db_digest(path: str) -> dict[str, str]:
    conn = ro_conn(path)
    try:
        out = {}
        for t in USER_TABLES:
            try:
                rows = conn.execute(f"SELECT * FROM {t}").fetchall()
            except sqlite3.Error:
                rows = []
            out[t] = json.dumps(sorted(json.dumps(r, default=str) for r in rows), ensure_ascii=False)
        return out
    finally:
        conn.close()


def eval_user_sync(local: dict[str, str], cloud: dict[str, str]) -> Result:
    diff = [t for t in USER_TABLES if local.get(t) != cloud.get(t)]
    if diff:
        return Result("user_db_sync", "סנכרון נתוני המשתמש לענן", False,
                      "user.db המקומי שונה מהעותק בענן (" + ", ".join(diff) + ") - ייתכן שינוי שלא נדחף")
    return Result("user_db_sync", "סנכרון נתוני המשתמש לענן", True)


def check_user_sync(user_copy: str | None, local_path: str) -> Result:
    if not user_copy or not os.path.exists(local_path):
        return Result("user_db_sync", "סנכרון נתוני המשתמש לענן", True, "לא ניתן להשוות", unknown=True)
    return eval_user_sync(user_db_digest(local_path), user_db_digest(user_copy))


def check_integrity(paths: list[str]) -> Result:
    bad = []
    for p in paths:
        try:
            conn = ro_conn(p)
            try:
                if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    bad.append(os.path.basename(p))
            finally:
                conn.close()
        except Exception:
            bad.append(os.path.basename(p))
    if bad:
        return Result("db_integrity", "תקינות קובצי ה-DB", False, "בדיקת תקינות נכשלה: " + ", ".join(bad))
    return Result("db_integrity", "תקינות קובצי ה-DB", True)


def eval_tasks(rows: list[dict], now: dt.datetime) -> Result:
    bad = []
    for r in rows:
        code = r.get("r")
        try:
            last = dt.datetime.fromisoformat(str(r.get("t")))
            if last.tzinfo is None:
                last = last.astimezone()
            age = (now - last).total_seconds() / 60
        except Exception:
            age = None
        if code not in (0, 267009):
            bad.append(f"{r.get('n')} (קוד {code})")
        elif age is not None and age > 30:
            bad.append(f"{r.get('n')} לא רץ {age:.0f} דקות")
    if bad:
        return Result("tasks", "משימות מתוזמנות מקומיות", False, "; ".join(bad))
    return Result("tasks", "משימות מתוזמנות מקומיות", True)


def check_tasks() -> Result:
    ps = ("Get-ScheduledTask -TaskName " + ",".join(WATCHED_TASKS) + " | ForEach-Object { $i = $_ | Get-ScheduledTaskInfo; "
          "[pscustomobject]@{n=$_.TaskName; r=[int]$i.LastTaskResult; t=$i.LastRunTime.ToString('o')} } | ConvertTo-Json -Compress")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, text=True, timeout=40, **NO_WINDOW)
        data = json.loads(r.stdout)
        rows = data if isinstance(data, list) else [data]
    except Exception as e:
        return Result("tasks", "משימות מתוזמנות מקומיות", True, str(e), unknown=True)
    return eval_tasks(rows, dt.datetime.now().astimezone())


def eval_calendar(latest_year: int | None, today: dt.date) -> Result:
    title = "לוח חגי הבורסה בת\"א"
    if latest_year is None:
        return Result("calendar", title, False, "קובץ ימי החג ריק או חסר")
    if latest_year < today.year or (today >= dt.date(today.year, 12, 17) and latest_year < today.year + 1):
        need = today.year if latest_year < today.year else today.year + 1
        return Result("calendar", title, False, f"ב-data/tase_closed_days.csv אין ימי חג ל-{need}; בימי חג עלולות להיווצר התראות שווא. נדרש עדכון מהלוח הרשמי של TASE")
    return Result("calendar", title, True)


def check_calendar() -> Result:
    from src import market_hours
    years = []
    try:
        with open(os.path.join(ROOT, "data", "tase_closed_days.csv"), encoding="utf-8") as f:
            for line in f:
                head = line.split(",")[0].strip()
                if len(head) >= 4 and head[:4].isdigit():
                    years.append(int(head[:4]))
    except OSError:
        pass
    return eval_calendar(max(years) if years else None, market_hours.israel_today())


def check_disk() -> Result:
    free = shutil.disk_usage(ROOT).free
    if free < DISK_MIN_FREE_BYTES:
        return Result("disk", "מקום פנוי בדיסק", False, f"נשארו {free / 1024 ** 3:.1f}GB")
    return Result("disk", "מקום פנוי בדיסק", True)


# ----------------------------- גיבוי -----------------------------

KEEP_DAYS = {"user": 14, "alerts": 7}


def backup_db(src: str, dst: str) -> None:
    """גיבוי עקבי דרך sqlite backup API (קריאה בלבד מהמקור), נכתב לקובץ זמני ומוחלף אטומית, ואז נבדק."""
    tmp = dst + ".tmp"
    s = ro_conn(src)
    d = sqlite3.connect(tmp)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    chk = sqlite3.connect(tmp)
    try:
        if chk.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("גיבוי לא עבר בדיקת תקינות")
    finally:
        chk.close()
    os.replace(tmp, dst)


def prune_backups(folder: str, today: dt.date) -> int:
    removed = 0
    for name in os.listdir(folder):
        for prefix, keep in KEEP_DAYS.items():
            if name.startswith(prefix + "_") and name.endswith(".db"):
                try:
                    d = dt.datetime.strptime(name[len(prefix) + 1:-3], "%Y%m%d").date()
                except ValueError:
                    continue
                if (today - d).days > keep:
                    os.remove(os.path.join(folder, name))
                    removed += 1
    return removed


def run_backup(state: dict, today: dt.date, local_dbs: dict[str, str]) -> Result:
    if state.get("backup_date") == today.isoformat():
        return Result("backup", "גיבוי יומי", True)
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = today.strftime("%Y%m%d")
        for prefix, src in local_dbs.items():
            if os.path.exists(src):
                backup_db(src, os.path.join(BACKUP_DIR, f"{prefix}_{stamp}.db"))
        prune_backups(BACKUP_DIR, today)
        state["backup_date"] = today.isoformat()
        return Result("backup", "גיבוי יומי", True)
    except Exception as e:
        return Result("backup", "גיבוי יומי", False, f"הגיבוי נכשל: {e}")


# ----------------------------- תיקונים (רשימה סגורה) -----------------------------

def _load_token() -> str | None:
    tok = os.environ.get("DIPRADAR_DISPATCH_TOKEN")
    if not tok and os.path.exists(TOKEN_PATH):
        try:
            tok = open(TOKEN_PATH, encoding="utf-8").read().strip()
        except OSError:
            tok = None
    return tok or None


def fix_restart_dashboard() -> tuple[bool, str]:
    subprocess.run(["schtasks", "/run", "/tn", "StockDashboardLauncher"], capture_output=True, timeout=30, **NO_WINDOW)
    return True, "הפעלתי מחדש את הדשבורד המקומי"


def fix_dispatch_scan() -> tuple[bool, str]:
    tok = _load_token()
    if not tok:
        return False, "אין טוקן להפעלת סריקה ב-GitHub, לכן לא הפעלתי אותה"
    try:
        r = _gh_get("actions/workflows/scan.yml/runs?per_page=3")
        if r.status_code == 200 and any(x.get("status") in ("queued", "in_progress") for x in r.json().get("workflow_runs", [])):
            return False, "סריקה כבר בתור או רצה כרגע"
        p = requests.post(f"{API}/actions/workflows/scan.yml/dispatches", json={"ref": "master"}, timeout=20,
                          headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json", "User-Agent": "dipradar-health-agent"})
        if p.status_code == 204:
            return True, "הפעלתי סריקה ב-GitHub"
        return False, f"הפעלת הסריקה נכשלה (HTTP {p.status_code})"
    except Exception as e:
        return False, f"הפעלת הסריקה נכשלה ({type(e).__name__})"


FIXERS = {"dashboard_local": fix_restart_dashboard, "scan_heartbeat": fix_dispatch_scan}


def fix_allowed(state: dict, key: str, now: dt.datetime) -> bool:
    f = state.setdefault("fixes", {}).get(key, {})
    last = f.get("last")
    if last and (now - dt.datetime.fromisoformat(last)).total_seconds() / 60 < FIX_COOLDOWN_MIN.get(key, 30):
        return False
    today_n = f.get("count", 0) if f.get("day") == now.date().isoformat() else 0
    return today_n < FIX_MAX_PER_DAY.get(key, 3)


def record_fix(state: dict, key: str, now: dt.datetime) -> None:
    f = state.setdefault("fixes", {}).setdefault(key, {})
    f["count"] = (f.get("count", 0) if f.get("day") == now.date().isoformat() else 0) + 1
    f["day"], f["last"] = now.date().isoformat(), now.isoformat(timespec="seconds")


# ----------------------------- מדיניות הודעות -----------------------------

def decide(state: dict, results: list[Result], now: dt.datetime) -> list[Result]:
    """מעדכן את מצב התקלות ומחזיר רק את אלה שצריך להודיע עליהן עכשיו. תקלה שחלפה: איפוס שקט (בלי הודעה)."""
    checks = state.setdefault("checks", {})
    due = []
    for r in results:
        if r.unknown:
            continue
        c = checks.get(r.key)
        if r.ok:
            if c:
                logger.info("חזר לתקין: %s (אחרי %s הרצות)", r.title, c.get("bad_runs"))
                del checks[r.key]
            continue
        c = checks.setdefault(r.key, {"bad_runs": 0, "first_bad": now.isoformat(timespec="seconds"), "notified": 0, "last_notified": None})
        c["bad_runs"] += 1
        c["detail"] = r.detail
        if c["bad_runs"] < NOTIFY_AFTER.get(r.key, 1):
            continue
        if c["notified"] == 0:
            due.append(r)
        elif c["notified"] <= MAX_REPEATS.get(r.key, DEFAULT_MAX_REPEATS):
            hours = (now - dt.datetime.fromisoformat(c["last_notified"])).total_seconds() / 3600
            if hours >= REPEAT_HOURS.get(r.key, DEFAULT_REPEAT_HOURS):
                due.append(r)
    return due


def mark_notified(state: dict, due: list[Result], now: dt.datetime) -> None:
    for r in due:
        c = state["checks"][r.key]
        c["notified"] += 1
        c["last_notified"] = now.isoformat(timespec="seconds")


def format_message(due: list[Result], state: dict) -> str:
    lines = ["⚠️ <b>DipRadar - דרוש טיפול</b>"]
    for r in due:
        c = state["checks"].get(r.key, {})
        lines.append(f"• <b>{r.title}</b>: {r.detail}")
        note = c.get("fix_note")
        lines.append(f"   ניסיתי: {note}" if note else "   אין תיקון אוטומטי לזה")
        if c.get("notified", 0) >= 1:
            lines.append(f"   (תזכורת {c['notified']}, פתוח מאז {str(c.get('first_bad', ''))[:16].replace('T', ' ')})")
    lines.append("פתח איתי שיחה כדי לטפל.")
    return "\n".join(lines)


# ----------------------------- הרצה -----------------------------

def load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


@contextlib.contextmanager
def single_instance():
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(LOCK_PATH) and time.time() - os.path.getmtime(LOCK_PATH) < 600:
        yield False
        return
    with open(LOCK_PATH, "w") as f:
        f.write(str(os.getpid()))
    try:
        yield True
    finally:
        with contextlib.suppress(OSError):
            os.remove(LOCK_PATH)


def collect(state: dict, now: dt.datetime, local_alerts: str, local_user: str, dry: bool) -> list[Result]:
    results = [check_dashboard_local(), check_tasks(), check_calendar(), check_disk()]
    results += check_ci()
    fetched = fetch_origin()
    with origin_db_copies() as cp:
        if fetched:
            results.append(check_heartbeat(cp.get("alerts.db")))
            results.append(check_signal_log(cp.get("alerts.db")))
            results.append(check_user_sync(cp.get("user.db"), local_user))
        else:
            logger.warning("git fetch נכשל - מדלג על בדיקות מבוססות origin")
    today = now.date()
    if state.get("integrity_date") != today.isoformat():
        r = check_integrity([p for p in (local_alerts, local_user) if os.path.exists(p)])
        results.append(r)
        if r.ok and not dry:
            state["integrity_date"] = today.isoformat()
    if not dry:
        results.append(run_backup(state, today, {"user": local_user, "alerts": local_alerts}))
    return results


def run(dry: bool = False) -> int:
    from src import config, notifier
    cfg = config.load_config()
    local_alerts, local_user = config.db_path(cfg), os.path.join(ROOT, "user.db")
    state = {} if dry else load_state()
    now = dt.datetime.now()
    results = collect(state, now, local_alerts, local_user, dry)
    if dry:
        for r in results:
            print(("OK  " if r.ok else "BAD ") + ("? " if r.unknown else "  ") + f"{r.key}: {r.title} {r.detail}")
        return 0
    for r in results:
        if r.ok or r.unknown:
            continue
        fixer = FIXERS.get(r.key)
        c = state.setdefault("checks", {}).setdefault(r.key, {"bad_runs": 0, "first_bad": now.isoformat(timespec="seconds"), "notified": 0, "last_notified": None})
        if fixer and fix_allowed(state, r.key, now):
            ok, note = fixer()
            record_fix(state, r.key, now)
            c["fix_note"] = note
            logger.info("תיקון %s: %s (%s)", r.key, note, "הופעל" if ok else "לא הופעל")
        elif fixer and not c.get("fix_note"):
            c["fix_note"] = "תיקון אוטומטי כבר נוסה לאחרונה"
    due = decide(state, results, now)
    if due:
        what = "; ".join(f"{r.key}: {r.detail}" for r in due)
        if notifier._telegram_creds(cfg) is None:
            # ערוץ הטלגרם כבוי בהגדרות (telegram.enabled=false בהגדרות המקומיות) - לא עוקפים החלטת משתמש. ההודעה לא נחשבת כנשלחה ותישלח
            # ברגע שהערוץ יודלק; ביומן נרשם רק פעם ב-6 שעות כדי לא להציף.
            last = state.get("no_channel_logged")
            if not last or (now - dt.datetime.fromisoformat(last)).total_seconds() > DEFAULT_REPEAT_HOURS * 3600:
                logger.warning("דרוש טיפול אך טלגרם כבוי בהגדרות, לא נשלחה הודעה: %s", what)
                state["no_channel_logged"] = now.isoformat(timespec="seconds")
        else:
            sent = notifier.send_telegram(cfg, format_message(due, state))
            logger.warning("דרוש טיפול: %s | נשלח=%s", what, sent is not None)
            if sent is not None:
                mark_notified(state, due, now)
    state["last_run"] = now.isoformat(timespec="seconds")
    save_state(state)
    return 0


def _setup_logging(dry: bool) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    if dry:
        logger.addHandler(logging.StreamHandler())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="בדיקה בלבד: בלי תיקון, שליחה, גיבוי וכתיבת מצב")
    args = ap.parse_args()
    _setup_logging(args.dry_run)
    with single_instance() as got:
        if not got:
            logger.info("הרצה קודמת עדיין פעילה - מדלג")
            return 0
        try:
            return run(args.dry_run)
        except Exception:
            logger.exception("הסוכן נפל")
            return 1


if __name__ == "__main__":
    sys.exit(main())
