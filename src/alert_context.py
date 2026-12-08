"""הקשר להתראה בכרטיס שנפתח: היסטוריית המניה, הקשר שוק. חישוב טהור (DataFrame -> dict) כדי שאפשר יהיה לבדוק שהמספרים בכרטיס
שווים לנתונים שמאחוריהם. הציור עצמו ב-ui_v3.alert_context_blocks."""
import pandas as pd

from . import post_alert, store, strategy as st

REGIME_LABEL = {
    "bull_calm": "שוק עולה ורגוע", "bull_volatile": "שוק עולה ותנודתי",
    "bear_calm": "שוק יורד ורגוע", "bear_volatile": "שוק יורד ותנודתי", "panic": "פאניקה בשוק",
}
_IL_INDICES = ("TA35", "TA125")


def load_history(conn, hold_days: int = st.HOLD_MAX_DAYS) -> pd.DataFrame:
    """כל ההתראות (כל השווקים, בלי ידניות והחרגות) עם outcome לפי היעד/סטופ של כל התראה והחזקה עד hold_days, ו-score."""
    post_alert.ensure_table(conn)
    alerts = store.read_alerts_df(conn, where="1=1" + store.exclusion_clause())
    alerts = alerts[alerts["is_manual_trade"].fillna(0) == 0].copy()
    merged = alerts.merge(post_alert.load_outcomes(conn), left_on="id", right_on="alert_id", how="left")
    pers = pd.to_numeric(merged["target_pct"], errors="coerce")
    ev = post_alert.evaluate(merged, pers.where(pers > 0, st.TARGET_PCT), hold_days)
    hours = ev["scan_ts"].astype(str).str[11:13].apply(lambda x: int(x) if x.isdigit() else None)
    ev["score"] = [
        st.signal_score(r["index_name"], r["pct_change"], r["intraday_recovery_pct"], r["dist_from_ma50_pct"], r["sector"], h)[0]
        for (_, r), h in zip(ev.iterrows(), hours)
    ]
    return ev


def _counts(g: pd.DataFrame) -> dict:
    vc = g["outcome"].value_counts()
    hit, stop, mid, pend = (int(vc.get(k, 0)) for k in ("hit_target", "hit_stop", "neither", "pending"))
    return {"hit": hit, "stop": stop, "mid": mid, "pending": pend, "resolved": hit + stop + mid}


def history_stats(hist: pd.DataFrame, ticker: str, alert_id: int, scan_date: str | None = None) -> dict | None:
    """התראות קודמות על אותה מניה (id קטן מההתראה הנוכחית). None אם אין."""
    if hist is None or hist.empty:
        return None
    prior = hist[(hist["ticker"] == ticker) & (hist["id"] < alert_id)].sort_values("id")
    if prior.empty:
        return None
    out = {"n": int(len(prior)), "since": str(prior["scan_date"].iloc[0]), **_counts(prior)}
    out["gap"] = None
    if scan_date:
        cal = (pd.Timestamp(scan_date) - pd.Timestamp(out["since"])).days
        out["gap"] = max(1, round(cal * 5 / 7 / out["n"]))  # ימי מסחר בממוצע בין התראות (קירוב: 5 מכל 7 ימים)
    out["buy"] = _counts(prior[prior["score"] >= 4])
    out["last"] = [
        {"date": str(r["scan_date"]), "pct": float(r["pct_change"]), "score": int(r["score"]), "outcome": r["outcome"]}
        for _, r in prior.tail(5).iloc[::-1].iterrows()
    ]
    return out


def sector_counts(hist: pd.DataFrame, row) -> dict | None:
    """כמה מניות מאותו סקטור (ובאותו שוק) התריעו ביום ההתראה, וביום ההתראות הקודם."""
    sector = row.get("sector")
    if hist is None or hist.empty or not sector or pd.isna(sector):
        return None
    il = (row.get("index_name") or "") in _IL_INDICES
    grp = hist[hist["index_name"].isin(_IL_INDICES) == il]
    day = str(row.get("scan_date"))
    today = grp[(grp["scan_date"] == day) & (grp["sector"] == sector)]
    earlier = grp[grp["scan_date"] < day]
    prev_day = str(earlier["scan_date"].max()) if not earlier.empty else None
    prev = int(earlier[(earlier["scan_date"] == prev_day) & (earlier["sector"] == sector)]["ticker"].nunique()) if prev_day else None
    return {"sector": sector, "today": max(int(today["ticker"].nunique()), 1), "prev": prev, "prev_day": prev_day}


def my_trades(closed: list[dict], holdings: list[dict], ticker: str, cur_price: float | None = None) -> dict:
    """העסקאות של המשתמש באותה מניה: סגורות (closed_trades) ופתוחות (אחזקות; תשואה מול המחיר הנוכחי אם ידוע). מהחדשה לישנה.
    pct = תשואה ברוטו באחוזים; pnl = רווח/הפסד ברוטו במטבע העסקה."""
    rows = []
    for t in closed:
        if t.get("ticker") != ticker:
            continue
        e, x = t.get("entry_price"), t.get("exit_price")
        rows.append({
            "entry": str(t.get("entry_at") or "")[:10], "exit": str(t.get("exit_at") or "")[:10], "open": False,
            "pct": (x / e - 1) * 100 if e and x else None, "pnl": t.get("gross_pnl"), "ccy": t.get("currency"),
        })
    for h in holdings:
        if h.get("ticker") != ticker:
            continue
        e = h.get("actual_entry_price")
        pct = (cur_price / e - 1) * 100 if (e and cur_price and not pd.isna(cur_price)) else None
        rows.append({"entry": str(h.get("bought_at") or "")[:10], "exit": "", "open": True, "pct": pct, "pnl": None, "ccy": None})
    rows.sort(key=lambda r: r["entry"], reverse=True)
    done = [r for r in rows if not r["open"] and r["pct"] is not None]
    return {
        "rows": rows, "n": len(rows), "wins": sum(1 for r in done if r["pct"] > 0), "losses": sum(1 for r in done if r["pct"] <= 0),
        "open": sum(1 for r in rows if r["open"]),
    }
