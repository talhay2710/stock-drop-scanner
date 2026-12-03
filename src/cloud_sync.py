"""מסנכרן שינויים מקומיים (הגדרות + DB) לענן - commit+push אוטומטי ל-git, כדי
שהאתר הציבורי (Streamlit Cloud) יתעדכן כמעט מיידית בלי פעולה ידנית. נכשל
בשקט (רק מתעד אזהרה) אם אין רשת/git לא זמין - לא אמור להקריס פעולת דשבורד
רגילה כמו שמירת הגדרה או פתיחת פוזיציה."""
import logging
import os
import shutil
import subprocess

import yaml

from . import store
from .config import ROOT_DIR, CONFIG_PATH, CONFIG_EXAMPLE_PATH, tester_mode

logger = logging.getLogger(__name__)

_SECRET_KEYS = {"bot_token", "chat_id"}


def _write_example_config_from_local() -> None:
    import os
    if not os.path.exists(CONFIG_PATH):
        return
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    telegram = cfg.get("telegram", {})
    for key in _SECRET_KEYS:
        if key in telegram:
            telegram[key] = ""
    # ui_prefs (שמירת בחירת המסננים האחרונה בקובץ מקומי) - מקומי בלבד: בציבורי הקובץ משותף לכל הגולשים, אז בחירה של
    # גולש אחד הייתה נראית לכולם. ui_v3 (עיצוב חדש) כבר עולה גם לציבורי (18.10.2026) - הדגל עובר כמו שהוא.
    cfg["ui_prefs"] = False
    cfg["use_st_iframe"] = False  # st.iframe במקום components.html: מדליקים בציבורי רק אחרי שאומת ויזואלית (ר' dipradar_app._html_frame)
    with open(CONFIG_EXAMPLE_PATH, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)


_MAX_PUSH_ATTEMPTS = 10

# בלי creationflags=CREATE_NO_WINDOW, כל קריאה ל-git.exe מהדשבורד המקומי
# (שרץ תחת pythonw.exe - ללא קונסולה משלו, ר' setup_task_scheduler_dashboard_watchdog.ps1)
# פותחת חלון קונסולה נפרד משלה - עד 4 חלונות שחורים על כל שמירת הגדרה אחת.
# לא רלוונטי בענן (Linux) - creationflags הוא פרמטר ספציפי ל-Windows בלבד.
_NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def _git_run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(args, **kwargs, **_NO_WINDOW)


def refresh_alerts_db_if_clean() -> bool:
    """מרענן את alerts.db המקומי מהעותק העדכני בענן - נקרא ממש לפני כל כתיבה חדשה לאחזקות (פתיחה/סגירת פוזיציה), כדי שהקובץ
    המקומי לא יישאר מאחור אחרי סריקות ענן שקרו במהלך היום (1.9.2026: הדשבורד הראה 1 מתוך 40 התראות של היום).

    alerts.db (=נתוני הסורק) נכתב רק ע"י הסורק בענן; העותק המקומי אף פעם לא מקור אמת -> תמיד בטוח לרענן. user.db לא נוגעים
    (כותב יחיד: המחשב הזה). מחזיר True אם רוענן בפועל."""
    if tester_mode():
        return False
    _git = ["git", "-C", ROOT_DIR]
    try:
        _git_run(_git + ["fetch", "origin"], check=True, capture_output=True, timeout=20)
        _git_run(_git + ["checkout", "origin/master", "--", "alerts.db"], check=True, capture_output=True, timeout=15)
        return True
    except Exception as e:
        stderr = getattr(e, "stderr", None)
        stderr_text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr
        logger.warning("רענון alerts.db מהענן נכשל: %s | stderr: %s", e, stderr_text)
        return False


def sync_to_cloud(reason: str = "", include_db: bool = False) -> str:
    """מעדכן config.example.yaml מתוך config.yaml המקומי (בלי סודות), ודוחף אותו ל-git אם יש שינוי אמיתי. מחזיר
    "pushed"/"no_change"/"failed" - לא bool, כדי שהקורא יוכל להבדיל "אין מה לסנכרן" מ"ניסה ונכשל".

    include_db=True דוחף גם את user.db (פתיחה/סגירת פוזיציה, מעקב, התראות מחיר - נתוני המשתמש). alerts.db (=נתוני הסורק) לא נדחף
    מכאן לעולם: כותב יחיד לכל קובץ (הסורק -> alerts.db, המחשב הזה -> user.db), כך שאין התנגשות ואין מה למזג (לפני 19.11.2026
    נתוני המשתמש ישבו בתוך alerts.db, והתנגשויות איתו דרסו בשקט פעולות אמיתיות: 20.8, 24.8, 17.9.2026).

    למה לא git pull --rebase: אפשר לקרוא את הענף המקומי ל-origin ללא הרס; במקום זה, בכל כשל push: fetch ואז reset --soft ל-origin/master
    (לא --hard: הוא היה מוחק עבודה לא-שמורה אחרת ב-working tree, 21.8.2026) והקומיט שלנו נוצר מחדש מעליו."""
    if tester_mode():  # אפליקציית בודק: אף פעם לא דוחפים לגיט (הנתונים של הבודק נשארים אצלו)
        return "no_change"
    if not os.path.exists(CONFIG_PATH):
        # רק המחשב של הבעלים (שבו יש config.yaml, שאינו בגיט) דוחף. באתר הציבורי בענן אין config.yaml - שם אף פעם לא דוחפים
        # (אומת 19.11.2026: כל 411 קומיטי "Sync from local" בהיסטוריה הם של המחשב המקומי). כך נשמר כותב יחיד לנתוני המשתמש.
        return "no_change"
    _git = ["git", "-C", ROOT_DIR]
    paths = ["config.example.yaml", "user.db"] if include_db else ["config.example.yaml"]
    try:
        _write_example_config_from_local()
        _git_run(_git + ["add"] + paths, check=True, capture_output=True, timeout=15)
        diff = _git_run(_git + ["diff", "--cached", "--quiet", "--"] + paths, capture_output=True, timeout=15)
        if diff.returncode == 0:
            return "no_change"

        msg = f"Sync from local: {reason}" if reason else "Sync from local"
        # "-- " + paths (לא "git commit -m msg" סתמי): commit בלי pathspec מצרף את *כל* מה שכרגע ב-index, לא רק את מה שהתווסף
        # כאן - כך alerts.db "נתפס" בטעות לקומיט (26.8.2026) ודרס state של הבוט. ה-pathspec מבטיח שרק הנתיבים המיועדים נכנסים.
        _git_run(_git + ["commit", "-m", msg, "--"] + paths, check=True, capture_output=True, timeout=15)

        for attempt in range(1, _MAX_PUSH_ATTEMPTS + 1):
            push = _git_run(_git + ["push", "--quiet"], capture_output=True, timeout=45)
            if push.returncode == 0:
                return "pushed"
            logger.warning(
                "push נדחה (ניסיון %d/%d) - מסתנכרן מחדש עם origin: %s",
                attempt, _MAX_PUSH_ATTEMPTS, push.stderr.decode("utf-8", "replace").strip(),
            )
            _git_run(_git + ["fetch", "origin"], check=True, capture_output=True, timeout=20)
            _git_run(_git + ["reset", "--soft", "origin/master"], check=True, capture_output=True, timeout=15)
            # האינדקס עדיין מחזיק את alerts.db של ה-HEAD הקודם; מיישרים אותו (ואת הקובץ) ל-origin כדי שלא יישאר "שינוי" מדומה.
            _git_run(_git + ["checkout", "origin/master", "--", "alerts.db"], check=True, capture_output=True, timeout=15)
            _git_run(_git + ["commit", "-m", msg, "--"] + paths, check=True, capture_output=True, timeout=15)

        logger.warning("סנכרון לענן נכשל (%s): push נדחה %d פעמים ברציפות", reason, _MAX_PUSH_ATTEMPTS)
        return "failed"
    except Exception as e:
        stderr = getattr(e, "stderr", None)
        stderr_text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr
        logger.warning("סנכרון לענן נכשל (%s): %s | stderr: %s", reason, e, stderr_text)
        return "failed"
