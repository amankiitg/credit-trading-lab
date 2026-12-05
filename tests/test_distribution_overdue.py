"""The overdue short-distribution alert: fires, stays quiet, and never double counts.

The measured case is the December 2026 cycle: the book was short all four monthly
payers, they went ex on 2026-12-01 with a declared pay date of 2026-12-04, and the
broker has not booked the debit. Every later session then reconciles against an
add-back that will never be reversed, so the run has to say so.
"""

from __future__ import annotations

import pytest

import risk.distribution_overdue as od
from execution.daily_summary import RunSummary, body_for

# The NYSE sessions around the December ex-date and pay date.
SESSIONS = [
    "2026-11-30",
    "2026-12-01",
    "2026-12-02",
    "2026-12-03",
    "2026-12-04",
    "2026-12-07",
    "2026-12-08",
    "2026-12-09",
]

# The four declared December distributions and the book's short shares on the ex-date.
PER_SHARE = {
    "TLT": {"2026-12-01": 0.3253},
    "IEF": {"2026-12-01": 0.3058},
    "HYG": {"2026-12-01": 0.3950},
    "LQD": {"2026-12-01": 0.4392},
}
SHARES = {"2026-12-01": {"TLT": -337.0, "IEF": -293.0, "HYG": -327.0, "LQD": -252.0}}
DECLARED = {
    ("TLT", "2026-12-01"): "2026-12-04",
    ("IEF", "2026-12-01"): "2026-12-04",
    ("HYG", "2026-12-01"): "2026-12-04",
    ("LQD", "2026-12-01"): "2026-12-04",
}
# What the broker books when it does pay: negative for a short, one row per fund.
PAID = [
    {"id": "20261204001", "symbol": "TLT", "date": "2026-12-04", "net_amount": "-109.63"},
    {"id": "20261204002", "symbol": "IEF", "date": "2026-12-04", "net_amount": "-89.60"},
    {"id": "20261204003", "symbol": "HYG", "date": "2026-12-04", "net_amount": "-129.17"},
    {"id": "20261204004", "symbol": "LQD", "date": "2026-12-04", "net_amount": "-110.68"},
]


def _check(as_of: str, *, debits=(), per_share=None, shares=None, declared=None):
    return od.check(
        as_of=as_of,
        sessions=SESSIONS,
        per_share=per_share or PER_SHARE,
        shares=shares or SHARES,
        debits=list(debits),
        declared_pay_dates=DECLARED if declared is None else declared,
    )


def test_the_alert_fires_when_the_debit_is_overdue() -> None:
    """Two sessions past the pay date with no ledger row: the line names both."""
    report = _check("2026-12-09")

    assert report["overdue"], "four short accruals are waiting on one debit"
    assert {row["ticker"] for row in report["overdue"]} == {"TLT", "IEF", "HYG", "LQD"}
    assert report["total"] == pytest.approx(-439.07, abs=0.01)
    assert report["line"].startswith("[WARN] distribution debit overdue: ")
    assert "HYG, IEF, LQD, TLT" in report["line"]
    assert "-439.07" in report["line"]
    assert "pay date 2026-12-04" in report["line"]


def test_no_alert_when_the_broker_debit_is_present() -> None:
    """The same accruals, the same day, with the four rows in the ledger."""
    report = _check("2026-12-09", debits=PAID)

    assert report["overdue"] == []
    assert report["line"] is None
    assert report["total"] == 0.0
    assert sorted(report["matched_ids"]) == [row["id"] for row in PAID]


def test_no_alert_before_the_grace_period_has_passed() -> None:
    """The pay date itself, and one session after it, are still inside the grace."""
    assert _check("2026-12-04")["line"] is None
    assert _check("2026-12-07")["line"] is None
    # Two sessions after the pay date is the first day it counts.
    assert _check("2026-12-08")["line"] is not None


def test_one_activity_id_can_never_clear_two_accruals_or_count_twice() -> None:
    """Two ex-dates for one fund, one debit row read twice.

    The row is passed in twice, which is what two overlapping session reads look like.
    It must clear exactly one accrual and appear once in the total: the other ex-date
    stays overdue, and the amount owed is one period, not two.
    """
    per_share = {"TLT": {"2026-11-02": 0.3432, "2026-12-01": 0.3253}}
    shares = {
        "2026-11-02": {"TLT": -337.0},
        "2026-12-01": {"TLT": -337.0},
    }
    single = {"id": "20261204001", "symbol": "TLT", "date": "2026-12-04"}

    report = _check(
        "2026-12-09",
        debits=[single, dict(single)],
        per_share=per_share,
        shares=shares,
        declared={},
    )

    assert report["matched_ids"] == ["20261204001"], "one id, counted once"
    assert len(report["overdue"]) == 1, "the other ex-date is still undebited"
    assert report["overdue"][0]["ex_date"] == "2026-12-01", "the older accrual was cleared"
    assert report["total"] == pytest.approx(-337.0 * 0.3253, abs=0.01)


def test_a_debit_for_another_fund_does_not_clear_this_one() -> None:
    """Matching is by symbol, not by "the broker paid something that day"."""
    report = _check("2026-12-09", debits=PAID[:1])

    assert [row["ticker"] for row in report["overdue"]] == ["HYG", "IEF", "LQD"]
    assert report["matched_ids"] == ["20261204001"]


def test_a_long_position_is_not_watched() -> None:
    """Only the short leg needs the broker to take cash out; the long leg nets out."""
    shares = {"2026-12-01": {"TLT": 337.0}}

    report = _check("2026-12-09", shares=shares, per_share={"TLT": {"2026-12-01": 0.3253}})

    assert report["accruals"] == 0
    assert report["line"] is None


# ------------------------------------------------------------------ the run's wiring

def test_check_for_run_reads_the_pieces_and_returns_the_line(monkeypatch) -> None:
    monkeypatch.setattr(od, "_per_share_from_cache", lambda days, as_of: PER_SHARE)
    monkeypatch.setattr(od, "_shares_by_session", lambda sessions: SHARES)
    monkeypatch.setattr(od, "declared_pay_dates", lambda path=None: DECLARED)
    monkeypatch.setattr(
        "execution.alpaca_paper.fetch_distribution_activities",
        lambda client, start, end: [],
    )

    report = od.check_for_run(as_of="2026-12-09", sessions=SESSIONS, client=object())

    assert report["status"] == "ok"
    assert "-439.07" in report["line"]


def test_check_for_run_names_a_failed_read_instead_of_reporting_a_quiet_day(monkeypatch) -> None:
    """An unreadable cache is a fact about the read, and the email has to say which."""
    monkeypatch.setattr(od, "_per_share_from_cache", lambda days, as_of: {})

    report = od.check_for_run(as_of="2026-12-09", sessions=SESSIONS, client=object())

    assert report["status"] == "unavailable"
    assert report["line"] is None

    summary = RunSummary(job="run_signal", run_date="2026-12-09")
    summary.record_distribution_overdue(report)
    body = body_for(summary)

    assert "Distribution debit check: not available (no distribution cache)" in body


def test_the_alert_line_reaches_the_run_email(monkeypatch) -> None:
    """End to end: the report the run builds renders the exact [WARN] line."""
    monkeypatch.setattr(od, "_per_share_from_cache", lambda days, as_of: PER_SHARE)
    monkeypatch.setattr(od, "_shares_by_session", lambda sessions: SHARES)
    monkeypatch.setattr(od, "declared_pay_dates", lambda path=None: DECLARED)
    monkeypatch.setattr(
        "execution.alpaca_paper.fetch_distribution_activities",
        lambda client, start, end: [],
    )
    report = od.check_for_run(as_of="2026-12-09", sessions=SESSIONS, client=object())

    summary = RunSummary(job="run_signal", run_date="2026-12-09")
    summary.record_distribution_overdue(report)
    body = body_for(summary)

    assert "[WARN] distribution debit overdue: HYG, IEF, LQD, TLT -439.07" in body
    assert "pay date 2026-12-04" in body
