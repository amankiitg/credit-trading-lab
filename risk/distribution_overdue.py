"""A short's distribution that the broker never debited.

The reconciliation adds a short position's ex-date carry back on the ex-date, because
paper does not take the cash until the pay date. That add-back is only right while the
debit is still to come. Once the pay date has passed and the broker has booked nothing,
the add-back stands forever and every later session is measured against an expectation
that will never arrive. Nothing else notices, because an absent debit is an empty list,
which reads exactly like "this session had no distributions at all".

So this names it, and nothing more: no window is widened for booking and no amount is
added to distribution_pnl here. The booking read stays exactly as narrow as it was, on
purpose, so one debit can never be counted against two sessions.

The alert is schedule-aware (a declared pay date when the override carries one,
otherwise the issuer's usual lag), gives the broker two sessions of grace for a late
posting, and is idempotent by broker activity id: one activity row covers one accrual,
and a row seen twice still covers only one.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

# A monthly bond fund pays three sessions after the ex-date (ex Monday, pay Thursday).
# Used only when the override row carries no declared pay date.
DEFAULT_PAY_LAG_SESSIONS = 3

# Two sessions of grace, so a debit that posts a day or two late does not raise an
# alert on its own pay date.
GRACE_SESSIONS = 2


def debits_by_activity_id(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict]:
    """One entry per broker activity id, which is the only dedupe that is safe.

    The same debit arrives more than once across reads, and two reads of it are not two
    debits. Keeping the first row per id makes the count independent of how many times
    a window was read.
    """
    out: dict[str, dict] = {}
    for row in rows:
        activity_id = str(row.get("id") or "").strip()
        if not activity_id or activity_id in out:
            continue
        out[activity_id] = dict(row)
    return out


def _session_after(sessions: list[str], day: str, count: int) -> str | None:
    """The session `count` sessions after `day`, or None past the end of the list."""
    if day in sessions:
        index = sessions.index(day)
    else:
        index = next((i for i, s in enumerate(sessions) if s >= day), None)
        if index is None:
            return None
    target = index + count
    return sessions[target] if 0 <= target < len(sessions) else None


def short_accruals(
    *,
    per_share: Mapping[str, Mapping[str, float]],
    shares: Mapping[str, Mapping[str, float]],
    sessions: list[str],
    declared_pay_dates: Mapping[tuple[str, str], str] | None = None,
) -> list[dict]:
    """Every ex-date accrual the book owed, as a short, with the session its debit is due.

    {ticker: {ex_date: per-share amount}} crossed with {session: {ticker: shares}}. A
    long position is skipped: the broker credits it on the pay date and the book's carry
    credits it on the ex-date, so the two net out on their own and there is nothing to
    watch. Only the short leg needs the broker to take cash out.
    """
    declared = declared_pay_dates or {}
    accruals: list[dict] = []
    for ticker in sorted(per_share):
        for ex_date in sorted(per_share[ticker]):
            held = float((shares.get(ex_date) or {}).get(ticker, 0.0))
            if held >= 0:
                continue
            pay_date = declared.get((ticker, ex_date)) or _session_after(
                sessions, ex_date, DEFAULT_PAY_LAG_SESSIONS
            )
            if not pay_date:
                continue
            accruals.append(
                {
                    "ticker": ticker,
                    "ex_date": ex_date,
                    "pay_date": pay_date,
                    "amount": held * float(per_share[ticker][ex_date]),
                }
            )
    return accruals


def overdue_debits(
    accruals: Iterable[Mapping[str, Any]],
    *,
    debits: Iterable[Mapping[str, Any]],
    sessions: list[str],
    as_of: str,
) -> dict:
    """Which of `accruals` are past their grace period with no broker debit behind them.

    An accrual is covered by at most one activity id, and an id covers at most one
    accrual, so a debit that shows up in two reads cannot clear two ex-dates and cannot
    be counted twice in the total.
    """
    available = debits_by_activity_id(debits)
    used: set[str] = set()
    pending: list[dict] = []

    for accrual in sorted(accruals, key=lambda a: (a["ex_date"], a["ticker"])):
        due = _session_after(sessions, accrual["pay_date"], GRACE_SESSIONS) or accrual[
            "pay_date"
        ]
        if str(as_of) < due:
            continue
        match = None
        for activity_id in sorted(available):
            if activity_id in used:
                continue
            row = available[activity_id]
            if str(row.get("symbol") or "").upper() != accrual["ticker"]:
                continue
            if str(row.get("date") or "") < accrual["pay_date"]:
                continue
            match = activity_id
            break
        if match is None:
            pending.append(dict(accrual))
        else:
            used.add(match)

    total = sum(float(a["amount"]) for a in pending)
    return {
        "overdue": pending,
        "total": total,
        "matched_ids": sorted(used),
        "line": alert_line(pending, total),
    }


def alert_line(pending: Iterable[Mapping[str, Any]], total: float) -> str | None:
    """The one line the run email carries, or None when nothing is overdue."""
    rows = list(pending)
    if not rows:
        return None
    tickers = ", ".join(sorted({str(row["ticker"]) for row in rows}))
    pay_dates = ", ".join(sorted({str(row["pay_date"]) for row in rows}))
    return (
        f"[WARN] distribution debit overdue: {tickers} {float(total):+,.2f} "
        f"(pay date {pay_dates})"
    )


def check(
    *,
    as_of: str,
    sessions: list[str],
    per_share: Mapping[str, Mapping[str, float]],
    shares: Mapping[str, Mapping[str, float]],
    debits: Iterable[Mapping[str, Any]],
    declared_pay_dates: Mapping[tuple[str, str], str] | None = None,
) -> dict:
    """Accruals, matcher and line in one call, for the run to hand straight to the email.

    Never raises on the caller's behalf: an empty result and a report of no overdue
    debits are the same thing here, and the caller decides how a failed read is named.
    """
    accruals = short_accruals(
        per_share=per_share,
        shares=shares,
        sessions=sessions,
        declared_pay_dates=declared_pay_dates,
    )
    report = overdue_debits(accruals, debits=debits, sessions=sessions, as_of=as_of)
    report["accruals"] = len(accruals)
    return report

def declared_pay_dates(path: "str | Path | None" = None) -> dict:
    """{(ticker, ex_date): declared pay date} from the override CSV, when it carries one.

    The column is optional: rows without it fall back to DEFAULT_PAY_LAG_SESSIONS, so an
    older override file keeps working and the check never invents a pay date it was not
    given.
    """
    from pathlib import Path

    import pandas as pd

    from signals.dividends import DISTRIBUTIONS_OVERRIDE

    target = Path(path) if path is not None else Path(DISTRIBUTIONS_OVERRIDE)
    if not target.exists():
        return {}
    frame = pd.read_csv(target)
    if "pay_date" not in frame.columns:
        return {}
    out: dict = {}
    for _, row in frame.iterrows():
        pay_date = str(row.get("pay_date") or "").strip()
        if not pay_date or pay_date.lower() == "nan":
            continue
        ticker = str(row["ticker"]).strip().upper()
        out[(ticker, str(row["ex_date"]).strip())] = pay_date
    return out


def _per_share_from_cache(lookback_days: int, as_of: str) -> dict:
    """{ticker: {ex_date: per-share amount}} from the committed dividend cache."""
    from datetime import date, timedelta
    from pathlib import Path

    import pandas as pd

    from signals.dividends import RAW_DIR
    from signals.etf_universe import UNIVERSE

    floor = (date.fromisoformat(as_of) - timedelta(days=lookback_days)).isoformat()
    out: dict = {}
    for ticker in UNIVERSE:
        path = Path(RAW_DIR) / f"{ticker}_dividends.parquet"
        if not path.exists():
            continue
        series = pd.read_parquet(path)["dividend"]
        recent = series[(series > 0) & (series.index.astype(str) >= floor)]
        if len(recent):
            out[ticker] = {
                str(index)[:10]: float(value) for index, value in recent.items()
            }
    return out


def _shares_by_session(sessions: list[str]) -> dict:
    """{session: {ticker: shares}} for the sessions the accruals care about."""
    from dashboard.supabase_client import fetch_positions

    rows = fetch_positions(latest_only=False, raise_on_error=True)
    wanted = set(sessions)
    out: dict = {}
    for row in rows:
        day = str(row.get("trade_date"))[:10]
        if day not in wanted:
            continue
        out.setdefault(day, {})[str(row.get("ticker"))] = float(row.get("shares") or 0.0)
    return out


def check_for_run(
    *,
    as_of: str,
    sessions: list[str],
    client=None,
    log=None,
    lookback_days: int = 45,
) -> dict:
    """Read the ledger, the positions and the cache, and return the overdue report.

    Never raises: a failed read is named in the report so the run can say the check did
    not happen, which is not the same as a check that found nothing.
    """
    import logging

    log = log or logging.getLogger("sleeve_pnl.overdue")
    try:
        per_share = _per_share_from_cache(lookback_days, as_of)
        if not per_share:
            return {"status": "unavailable", "reason": "no distribution cache", "line": None}
        ex_dates = sorted({d for by_date in per_share.values() for d in by_date})
        shares = _shares_by_session(ex_dates)

        from datetime import date, timedelta

        from execution.alpaca_paper import fetch_distribution_activities

        if client is None:
            return {"status": "unavailable", "reason": "no Alpaca client", "line": None}
        start = (date.fromisoformat(ex_dates[0]) - timedelta(days=2)).isoformat()
        end = (date.fromisoformat(as_of) + timedelta(days=1)).isoformat()
        debits = fetch_distribution_activities(client, start, end)

        report = check(
            as_of=as_of,
            sessions=sessions,
            per_share=per_share,
            shares=shares,
            debits=debits,
            declared_pay_dates=declared_pay_dates(),
        )
        report["status"] = "ok"
        if report["line"]:
            log.warning(report["line"])
        return report
    except Exception as exc:
        log.warning("distribution debit overdue check unavailable: %s", exc)
        return {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}", "line": None}
