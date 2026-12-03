#!/usr/bin/env bash
# צעד ה-commit המשותף לכל ה-workflows שכותבים ל-alerts.db (scan / daily_summary / morning_summary / weekly_report).
# מריצים מתוך שורש ה-repo:  bash ci_commit_alerts_db.sh
#
# נתוני המשתמש ב-user.db (כותב יחיד: המחשב המקומי), alerts.db נכתב רק כאן (כותב יחיד: הסורק). קבצים שונים -> git pull --rebase
# רגיל עובד (אין קונפליקט בינארי). הסורק רק קורא את user.db, אז שינוי מקרי בו (לא אמור לקרות) נזרק עם אזהרה.
# ר' DB_SPLIT_PLAN.md סעיף 12. (הפריסה הישנה, עם מיזוג SQL ב-resolve_alerts_db_conflict.py, הוסרה ב-3.12.2026.)
set -u

if [ "${GITHUB_ACTIONS:-}" = "true" ]; then  # רק בענן; בבדיקות המקומיות הזהות מגיעה ממשתני GIT_AUTHOR_*/GIT_COMMITTER_*
  git config user.name "Stock Scanner Bot"
  git config user.email "actions@github.com"
fi

tmp="${RUNNER_TEMP:-${TMPDIR:-/tmp}}"

if git diff --quiet -- alerts.db; then
  echo "No change in alerts.db, skipping commit."
  exit 0
fi

if [ -f user.db ] && ! git diff --quiet -- user.db; then
  echo "::warning::user.db was modified during the run (the scanner must only read it) - discarding the change."
  git checkout -- user.db
fi
cp alerts.db "$tmp"/alerts_ours.db
git add alerts.db
git commit -m "Update alerts.db [skip ci]" -- alerts.db
for i in 1 2 3 4 5; do
  if git push; then
    exit 0
  fi
  echo "Push rejected (attempt $i) - pull --rebase (user pushes only touch user.db/config, not alerts.db)..."
  if ! git pull --rebase --autostash; then
    # רק כותב אחר של alerts.db יכול לגרום לזה (ריצת סורק מקבילה - concurrency אמור למנוע). הסורק מנצח, כמו קודם.
    echo "::warning::alerts.db rebase conflict (another scanner run?) - keeping this run's version on top of origin."
    git rebase --abort 2>/dev/null
    git fetch origin
    git reset --hard origin/master
    cp "$tmp"/alerts_ours.db alerts.db
    git add alerts.db
    git commit -m "Update alerts.db [skip ci]" -- alerts.db
  fi
done
echo "Push still failing after 5 attempts - giving up for this run."
exit 1
