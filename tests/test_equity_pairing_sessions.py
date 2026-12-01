"""Weekend pairing, half days, and the 17:30 ET run whose close is not stamped yet.

The equity history keys each close by the session it belongs to: the broker writes the
stamp on the session's own New York evening (20:00 ET, or 17:00 ET on an early close),
so Friday's close is keyed Friday and Monday's is keyed Monday. This file pins what
follows from that:

  (a) Friday-to-Monday. The pair must be Monday's close minus Friday's close. A
      weekend date must never be treated as a session: asking for "the first stamp
      after Saturday" returns Monday's close, so a weekend key silently pairs the
      wrong days and produces a one-day move where a three-day one belongs.

  (b) 17:30 ET on the session being measured. run_signal fires at 21:30 UTC, which
      is 17:30 EDT / 16:30 EST -- after the 16:00 close, but the broker stamps the
      close at 20:00 ET, so at 17:30 on D that stamp does not exist yet. The
      reconciliation must say "residual not available (equity close not yet
      published)" and must not fall back to an earlier stamp: the earlier stamp is
      yesterday's close, and subtracting it from nothing is how a wrong-day pair gets
      invented.

  (c) The early close. 2026-11-27 (the Friday after Thanksgiving) closes at 13:00 ET
      and is stamped 17:00 ET that same day, so its close is keyed 11-27 like any
      other session. Reading closes as "the first stamp after the session" skipped
      that one and answered with the NEXT session's close, which is what made the
      2026-11-30 reconciliation compare 11-30 against itself. The last section of this
      file pins that case, and the Monday after a holiday next to it.

The tests drive the real code paths (equity_pair_reason, session_equity_change,
record_execution_component, body_for); only the broker reads are replaced, because
there is no reason to call Alpaca to test arithmetic on a mapping.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import execution.alpaca_paper as ap
import risk.execution_pnl as ep
from execution.daily_summary import RunSummary, body_for

NEW_YORK = ZoneInfo("America/New_York")
UTC = timezone.utc

# Real NYSE sessions around the weekend in question: Thu, Fri, Mon, Tue.
THU, FRI, MON, TUE = "2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10"
SESSIONS = [THU, FRI, MON, TUE]

# The keys the endpoint's stamps now carry: the session's own New York date.
FRI_CLOSE_STAMP = FRI
MON_CLOSE_STAMP = MON


class _NoBrokerCalls:
    """A client that must not be used: every read in these tests is injected."""

    def __getattr__(self, name):  # pragma: no cover - failing loudly is the point
        raise AssertionError(f"the test tried to call the broker: {name}")


def _equity(**by_stamp) -> dict[str, float]:
    return {stamp.replace("_", "-"): float(value) for stamp, value in by_stamp.items()}


# ------------------------------------------------------------------ (a) Fri -> Mon


def test_a_friday_to_monday_pair_uses_the_two_real_closes() -> None:
    """Friday 100,000 -> Monday 101,000 is +1,000 over the weekend, not over one day."""
    equity = _equity(**{FRI_CLOSE_STAMP: 100_000.0, MON_CLOSE_STAMP: 101_000.0})

    # Each close is keyed by its own session, so neither side of the pair needs a
    # date offset and no weekend key exists to be confused with one.
    assert ep.close_equity(equity, FRI) == 100_000.0
    assert ep.close_equity(equity, MON) == 101_000.0

    assert ep.session_equity_change(equity, SESSIONS, MON) == pytest.approx(1_000.0)
    assert ep.equity_pair_reason(equity, SESSIONS, MON) is None


def test_a_weekend_date_is_refused_rather_than_paired_with_mondays_close() -> None:
    """The trap, on both layers: Saturday is not a session and has no close.

    A weekend key must never be measured, and it must not quietly borrow Monday's
    close either: the lookup answers with nothing and the reason helper names the
    calendar, which is why the run path asks it before it believes a change.
    """
    equity = _equity(**{FRI_CLOSE_STAMP: 100_000.0, MON_CLOSE_STAMP: 101_000.0})

    assert ep.close_equity(equity, "2026-11-07") is None
    assert ep.session_equity_change(equity, SESSIONS, "2026-11-07") is None
    assert ep.equity_pair_reason(equity, SESSIONS, "2026-11-07") == (
        "2026-11-07 is not a trading session in the calendar"
    )


def test_the_weekend_dates_really_are_a_weekend() -> None:
    """The fixture above is checked against the calendar, not against my memory.

    Weekday numbers rather than exchange_calendars: the suite must not need a heavy
    calendar package to assert that Saturday is Saturday, and the session list the
    run uses comes from the close cache anyway. The holiday test belongs to the
    calendar module, not here.
    """
    day = lambda text: datetime.fromisoformat(text).weekday()  # noqa: E731

    assert day(THU) == 3 and day(FRI) == 4  # Thursday, Friday
    assert day("2026-11-07") == 5           # Saturday
    assert day("2026-11-08") == 6           # Sunday
    assert day(MON) == 0                    # Monday
    # Friday to Monday is one NYSE session apart in the list the run is given, which
    # is what the email means by "the previous session".
    assert SESSIONS[SESSIONS.index(MON) - 1] == FRI


# ------------------------------------------------------------------ (b) 17:30 ET


def test_at_1730_et_todays_close_stamp_does_not_exist_yet() -> None:
    """The timing, stated as a fact about the calendar rather than a comment.

    21:30 UTC is 17:30 New York in November. The session is today, and its close is
    stamped tomorrow, so the map cannot hold it: there is nothing to subtract yet.
    """
    now = datetime(2026, 11, 9, 17, 30, tzinfo=NEW_YORK)
    assert now.hour == 17 and now.minute == 30
    session = now.date().isoformat()
    assert session == MON
    # The stamp this session's close will carry is written at 20:00 ET tonight, two
    # and a half hours after the run.
    stamp_at = now.replace(hour=20, minute=0)
    assert stamp_at > now
    assert stamp_at.date().isoformat() == session

    # What the broker has written by this time: Friday's close, keyed Friday.
    equity = _equity(**{FRI_CLOSE_STAMP: 100_000.0})
    assert ep.close_equity(equity, MON) is None
    assert ep.session_equity_change(equity, SESSIONS, MON) is None
    assert ep.equity_pair_reason(equity, SESSIONS, MON) == "equity close not yet published"


def test_a_stamp_on_the_session_date_is_that_sessions_close() -> None:
    """A point dated 11-09 is Monday's close, because the stamp is dated in New York.

    This is the half of the convention that used to run the other way. While the labels
    carried the following calendar day, a stamp on D was the close of D-1 and using it
    as D's close would have been the naive pairing. Dated in New York it is D's own
    close at 20:00 ET, so the pair is measurable and the run measures it.
    """
    equity = _equity(**{FRI_CLOSE_STAMP: 100_000.0, MON: 99_999.0})

    assert ep.close_equity(equity, MON) == 99_999.0
    assert ep.session_equity_change(equity, SESSIONS, MON) == pytest.approx(-1.0)
    assert ep.equity_pair_reason(equity, SESSIONS, MON) is None


def test_the_email_says_residual_not_available_for_an_unpublished_close(monkeypatch) -> None:
    """End to end through the report and the renderer, on the 17:30 ET shape."""
    monkeypatch.setattr(ap, "fetch_session_fills", lambda client, session: [])
    monkeypatch.setattr(
        ap, "fetch_equity_history",
        lambda client, session: _equity(**{FRI_CLOSE_STAMP: 100_000.0}),
    )

    report = ep.record_execution_component(
        session=MON,
        close_now={"SPY": 752.0},
        sessions=SESSIONS,
        carry_total=0.0,
        book_total=190.53,
        carry_short=0.0,
        client=_NoBrokerCalls(),
    )

    assert report["status"] == "ok"  # the execution side was measured
    assert report["total"] == pytest.approx(0.0)
    assert report["reconciliation"] is None
    assert report["reconciliation_reason"] == "equity close not yet published"

    summary = RunSummary(job="run_signal", run_date=MON)
    summary.record_sleeve_pnl({"execution": report, "status": "ok", "written": True})
    body = body_for(summary)

    assert "residual not available (equity close not yet published)" in body, body
    # And nothing pretends to have paired two days.
    assert "vs equity change" not in body, body


def test_a_friday_to_monday_reconciliation_is_measured_on_the_real_pair(monkeypatch) -> None:
    """The weekend case end to end: +1,000 against a pipeline of +190.53 warns."""
    monkeypatch.setattr(ap, "fetch_session_fills", lambda client, session: [])
    monkeypatch.setattr(
        ap, "fetch_equity_history",
        lambda client, session: _equity(
            **{FRI_CLOSE_STAMP: 100_000.0, MON_CLOSE_STAMP: 101_000.0}
        ),
    )

    report = ep.record_execution_component(
        session=MON,
        close_now={"SPY": 752.0},
        sessions=SESSIONS,
        carry_total=0.0,
        book_total=190.53,
        carry_short=0.0,
        client=_NoBrokerCalls(),
    )

    assert report["reconciliation"] is not None
    assert report["reconciliation"]["nav_change"] == pytest.approx(1_000.0)
    assert report["reconciliation"]["expected"] == pytest.approx(190.53)
    assert report["reconciliation"]["gap"] == pytest.approx(809.47)
    assert report["reconciliation"]["warn"] is True


def test_a_failed_equity_read_is_named_not_reported_as_a_missing_close(monkeypatch) -> None:
    """The broad-except fix: a broker fault is not a calendar fact."""
    monkeypatch.setattr(ap, "fetch_session_fills", lambda client, session: [])

    def _unreadable(client, session):
        raise ap.EquityHistoryReadError(
            "equity history read failed: ConnectionError: read timed out"
        )

    monkeypatch.setattr(ap, "fetch_equity_history", _unreadable)

    report = ep.record_execution_component(
        session=MON,
        close_now={"SPY": 752.0},
        sessions=SESSIONS,
        carry_total=0.0,
        book_total=190.53,
        carry_short=0.0,
        client=_NoBrokerCalls(),
    )

    assert report["status"] == "ok"
    assert report["reconciliation"] is None
    assert report["reconciliation_reason"].startswith("equity history read failed:")

    summary = RunSummary(job="run_signal", run_date=MON)
    summary.record_execution_pnl(report)
    body = body_for(summary)
    assert "residual not available (equity history read failed: ConnectionError" in body, body
    assert "not yet published" not in body, body


# ------------------------------------------- (c) the 2026-11-27 early close, and holidays
#
# What the broker returned for the week of Thanksgiving, as timestamps. 11-26 is the
# holiday and has no point. 11-27 is a 13:00 ET early close, stamped 17:00 ET that same
# day, which is 22:00 UTC -- so its UTC date is 11-27 while every full session's UTC
# date is the following day. That is the whole bug in one row.
THANKSGIVING_STAMPS = [
    (1795654800, 99_914.80),   # 2026-11-25 20:00 ET, close of 11-25
    (1795816800, 98_610.91),   # 2026-11-27 17:00 ET, close of the 11-27 early close
    (1796086800, 97_993.08),   # 2026-11-30 20:00 ET, close of 11-30
]
THANKSGIVING_SESSIONS = ["2026-11-24", "2026-11-25", "2026-11-27", "2026-11-30"]


class _HistoryClient:
    """Returns a fixed portfolio history, in the shape the SDK hands back."""

    def __init__(self, stamps):
        self._stamps = stamps

    def get_portfolio_history(self, request):  # noqa: ARG002 - the request is not read
        class _History:
            timestamp = [int(stamp) for stamp, _ in self._stamps]
            equity = [float(value) for _, value in self._stamps]

        return _History()


def test_the_fetch_keys_each_close_by_its_own_new_york_session_date() -> None:
    """The key is the session, not the UTC date the stamp happens to fall on.

    Two failures are pinned here. The early close used to land on its own day while
    every full session landed on the next one, so no single offset could invert the
    labels. And dating in UTC can put two different closes on one key: a full session
    followed by an early close (2026-12-23, then 12-24) both fall on UTC 12-24, and a
    dict keyed that way keeps only the second.
    """
    read = ap.fetch_equity_history(_HistoryClient(THANKSGIVING_STAMPS), "2026-12-01")

    assert read == {
        "2026-11-25": 99_914.80,
        "2026-11-27": 98_610.91,
        "2026-11-30": 97_993.08,
    }
    # The UTC dates of the same stamps, which is what the old keying produced: the
    # early close on its own day and the other two one day late.
    utc_dates = [
        datetime.fromtimestamp(stamp, tz=UTC).date().isoformat()
        for stamp, _ in THANKSGIVING_STAMPS
    ]
    assert utc_dates == ["2026-11-26", "2026-11-27", "2026-12-01"]

    # A full session immediately followed by an early close survives as two rows.
    assert ap.fetch_equity_history(
        _HistoryClient([(1798074000, 90_000.0), (1798149600, 91_000.0)]), "2026-12-24"
    ) == {"2026-12-23": 90_000.0, "2026-12-24": 91_000.0}


def test_the_1127_early_close_is_paired_as_its_own_session() -> None:
    """11-30 against 11-27: -617.83, not a comparison of 11-30 with itself.

    Read as "the first stamp after the session" the same series answers 11-30 twice --
    the early close is skipped and the next stamp is 11-30's own -- so the nav change
    came out 0.00 and the session's entire book P&L (-617.83) was reported as residual.
    """
    read = ap.fetch_equity_history(_HistoryClient(THANKSGIVING_STAMPS), "2026-12-01")

    assert ep.close_equity(read, "2026-11-27") == pytest.approx(98_610.91)
    assert ep.session_equity_change(read, THANKSGIVING_SESSIONS, "2026-11-30") == pytest.approx(
        -617.83
    )

    # The same series read the old way, dated in UTC, reproduces the 0.00 exactly.
    utc_read = {
        datetime.fromtimestamp(stamp, tz=UTC).date().isoformat(): value
        for stamp, value in THANKSGIVING_STAMPS
    }
    assert ep._first_stamp_after(utc_read, "2026-11-27") == pytest.approx(97_993.08)
    assert ep._first_stamp_after(utc_read, "2026-11-30") == pytest.approx(97_993.08)


def test_the_monday_after_thanksgiving_pairs_across_the_holiday() -> None:
    """11-26 is not a session, so 11-30's previous session is 11-27, three days back.

    The pair is still the two real closes: the holiday neither creates a session nor
    shifts a key, because the keys come from the sessions the calendar enumerates.
    """
    read = ap.fetch_equity_history(_HistoryClient(THANKSGIVING_STAMPS), "2026-12-01")

    assert "2026-11-26" not in read, "the holiday has no close of its own"
    assert THANKSGIVING_SESSIONS[THANKSGIVING_SESSIONS.index("2026-11-30") - 1] == "2026-11-27"
    assert ep.equity_pair_reason(read, THANKSGIVING_SESSIONS, "2026-11-30") is None
    assert ep.equity_pair_reason(read, THANKSGIVING_SESSIONS, "2026-11-26") == (
        "2026-11-26 is not a trading session in the calendar"
    )


def test_a_monday_after_a_monday_holiday_pairs_over_the_long_weekend() -> None:
    """Labor Day 2026-09-07 is a holiday: Friday's close pairs with Tuesday's.

    The same shape as Thanksgiving, one session later in the year and with the holiday
    itself on a Monday, so the pair spans four calendar days.
    """
    sessions = ["2026-09-03", "2026-09-04", "2026-09-08"]
    read = {
        "2026-09-03": 100_000.0,
        "2026-09-04": 100_500.0,
        "2026-09-08": 100_100.0,
    }

    assert "2026-09-07" not in read
    assert ep.session_equity_change(read, sessions, "2026-09-08") == pytest.approx(-400.0)
    assert ep.published_closes(read, sessions) == read

