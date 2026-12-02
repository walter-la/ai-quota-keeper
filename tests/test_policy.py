from datetime import timedelta

import pytest

from ai_quota_keeper.redemption.policy import evaluate, next_redemption_point
from ai_quota_keeper.scheduler import next_trigger
from conftest import TZ, credit, snap, tpe
from ai_quota_keeper.config import Config

NOW1205 = tpe(2026, 11, 17, 12, 5)
NEXT1710 = tpe(2026, 11, 17, 17, 10)


def dec(credits, now=NOW1205, nxt=NEXT1710, **kw):
    return evaluate(snap(credits, **kw), now, nxt)


def test_expires_within_five_minutes_redeem():
    result = dec([credit(exp=tpe(2026, 11, 17, 12, 10))])[0]
    assert result.redeem and result.schedule_at is None


def test_expires_just_outside_five_minutes_schedule():
    expires = tpe(2026, 11, 17, 12, 10) + timedelta(microseconds=1)
    result = dec([credit(exp=expires)])[0]
    assert not result.redeem
    assert result.schedule_at == NOW1205 + timedelta(microseconds=1)


def test_expires_after_next_not_redeem():
    result = dec([credit(exp=NEXT1710 + timedelta(microseconds=1))])[0]
    assert not result.redeem and result.schedule_at is None


def test_expires_exactly_at_next_schedule():
    result = dec([credit(exp=NEXT1710)])[0]
    assert not result.redeem
    assert result.schedule_at == tpe(2026, 11, 17, 17, 5)


def test_2215_to_tomorrow_0700_cases():
    now, nxt = tpe(2026, 11, 17, 22, 15), tpe(2026, 11, 18, 7, 0)
    assert dec([credit(exp=tpe(2026, 11, 18, 1, 0))], now, nxt)[0].schedule_at == tpe(2026, 11, 18, 0, 55)
    assert dec([credit(exp=tpe(2026, 11, 18, 9, 0))], now, nxt)[0].schedule_at is None
    now2, nxt2 = tpe(2026, 11, 18, 7, 0), tpe(2026, 11, 18, 12, 5)
    assert dec([credit(exp=tpe(2026, 11, 18, 9, 0))], now2, nxt2)[0].schedule_at == tpe(2026, 11, 18, 8, 55)


def test_expired_not_redeem():
    assert not dec([credit(exp=NOW1205 - timedelta(minutes=1))])[0].redeem
    assert not dec([credit(exp=NOW1205)])[0].redeem        # 嚴格 now < expires


def test_not_started():
    assert not dec([credit(exp=tpe(2026, 11, 17, 17, 0), start=tpe(2026, 11, 17, 13, 0))])[0].redeem


@pytest.mark.parametrize("status", ["redeemed", "redeeming", "unknown"])
def test_used_or_non_available(status):
    assert not dec([credit(exp=tpe(2026, 11, 17, 17, 0), status=status)])[0].redeem


def test_no_expiry_conservative():
    d = dec([credit(exp=None)])[0]
    assert not d.redeem and "無到期" in d.reason


def test_no_credits():
    assert dec([]) == []
    assert dec([], count=0) == []


def test_multiple_earliest_first():
    ds = dec([credit("b", exp=tpe(2026, 11, 17, 12, 10)), credit("a", exp=tpe(2026, 11, 17, 12, 9)),
              credit("z", exp=tpe(2026, 11, 17, 12, 11))])
    assert [d.credit_id for d in ds] == ["a", "b", "z"]
    assert [d.redeem for d in ds] == [True, True, False]


def test_same_expiry_stable_order():
    e = tpe(2026, 11, 17, 15, 0)
    assert [d.credit_id for d in dec([credit("y", exp=e), credit("x", exp=e)])] == ["x", "y"]


def test_details_null_with_count():
    d = dec(None, count=2)
    assert len(d) == 1 and not d[0].redeem and "沒有券明細" in d[0].reason


def test_different_reset_type_not_redeemed():
    assert not dec([credit(exp=tpe(2026, 11, 17, 17, 0), rtype="unknown")])[0].redeem


def test_failed_snapshot_no_decisions():
    assert evaluate(snap([], ok=False), NOW1205, NEXT1710) == []


def test_next_redemption_point():
    c = Config()
    step = lambda t: next_trigger(t, c.triggers, TZ)
    s = snap([credit(exp=tpe(2026, 11, 30, 20, 0))])
    # 11/30 20:00 到期 → 最後可兌換排程點為 11/30 17:10（其下一次 11/30 22:15 已晚於到期）
    assert next_redemption_point(s, tpe(2026, 11, 17, 3, 0), step) == tpe(2026, 11, 30, 17, 10)
    s2 = snap([credit(exp=tpe(2026, 12, 1, 4, 0))])
    assert next_redemption_point(s2, tpe(2026, 11, 17, 3, 0), step) == tpe(2026, 11, 30, 22, 15)
    assert next_redemption_point(snap([credit(exp=None)]), tpe(2026, 11, 17, 3, 0), step) is None
