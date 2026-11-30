from datetime import datetime, timezone

from ai_quota_keeper.config import Config
from ai_quota_keeper.scheduler import current_slot, next_trigger, previous_trigger, slot_id
from conftest import TZ, tpe

C = Config()
T = (C.triggers, TZ)


def test_triggers_are_taipei_0700_1205_1710_2215():
    assert [t.strftime("%H:%M") for t in C.triggers] == ["07:00", "12:05", "17:10", "22:15"]


def test_next_0700_to_1205():
    assert next_trigger(tpe(2026, 11, 17, 7, 0), *T) == tpe(2026, 11, 17, 12, 5)


def test_next_1205_to_1710():
    assert next_trigger(tpe(2026, 11, 17, 12, 5), *T) == tpe(2026, 11, 17, 17, 10)


def test_next_1710_to_2215():
    assert next_trigger(tpe(2026, 11, 17, 17, 10), *T) == tpe(2026, 11, 17, 22, 15)


def test_next_2215_to_next_day_0700():
    assert next_trigger(tpe(2026, 11, 17, 22, 15), *T) == tpe(2026, 11, 18, 7, 0)


def test_month_end():
    assert next_trigger(tpe(2026, 11, 30, 22, 15), *T) == tpe(2026, 12, 1, 7, 0)


def test_year_end():
    assert next_trigger(tpe(2026, 12, 31, 22, 15), *T) == tpe(2027, 1, 1, 7, 0)


def test_utc_conversion():
    # 12:05 台北 = 04:05 UTC；傳入 UTC 時間仍得到正確台北時段
    utc = datetime(2026, 11, 17, 4, 5, tzinfo=timezone.utc)
    assert next_trigger(utc, *T) == tpe(2026, 11, 17, 17, 10)
    assert previous_trigger(utc, *T) == tpe(2026, 11, 17, 12, 5)
    assert tpe(2026, 11, 17, 7, 0).astimezone(timezone.utc).hour == 23  # 前一日 23:00 UTC


def test_boundary_exact_and_just_before():
    assert previous_trigger(tpe(2026, 11, 17, 12, 5), *T) == tpe(2026, 11, 17, 12, 5)
    assert previous_trigger(tpe(2026, 11, 17, 12, 4, 59), *T) == tpe(2026, 11, 17, 7, 0)
    assert next_trigger(tpe(2026, 11, 17, 12, 4, 59), *T) == tpe(2026, 11, 17, 12, 5)


def test_before_first_trigger_uses_yesterday_2215():
    assert previous_trigger(tpe(2026, 11, 17, 3, 0), *T) == tpe(2026, 11, 16, 22, 15)


def test_tolerance_and_missed():
    slot, ok = current_slot(tpe(2026, 11, 17, 7, 1, 59), C.triggers, TZ, 120)
    assert ok and slot == tpe(2026, 11, 17, 7, 0)
    slot, ok = current_slot(tpe(2026, 11, 17, 7, 2, 1), C.triggers, TZ, 120)
    assert not ok       # 遲到超過容許值 → missed，不補跑


def test_slot_id_stable():
    assert slot_id(tpe(2026, 11, 17, 7, 0)) == "2026-11-17T07:00+08:00"


def test_2215_boundary_and_tolerance():
    assert previous_trigger(tpe(2026, 11, 17, 22, 14, 59), *T) == tpe(2026, 11, 17, 17, 10)
    assert next_trigger(tpe(2026, 11, 17, 22, 14, 59), *T) == tpe(2026, 11, 17, 22, 15)
    slot, ok = current_slot(tpe(2026, 11, 17, 22, 16), C.triggers, TZ, 120)
    assert ok and slot == tpe(2026, 11, 17, 22, 15)
