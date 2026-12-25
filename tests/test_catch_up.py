"""固定班次錯過後補查 Reset 券。"""
import json
from datetime import timedelta

import pytest

from ai_quota_keeper import cli, orchestrator
from ai_quota_keeper.models import CreditsSnapshot
from ai_quota_keeper.orchestrator import catch_up_resets, global_lock, run_scheduled
from ai_quota_keeper.redemption.mock import MockRedemptionClient
from ai_quota_keeper.scheduler import slot_id
from conftest import FakeProvider, FakeRunner, credit, snap, tpe

PREV = tpe(2026, 12, 18, 7, 0)
SLOT = tpe(2026, 12, 18, 12, 5)
BOOT = tpe(2026, 12, 18, 12, 30)
NEXT = tpe(2026, 12, 18, 17, 10)
EXPIRES = tpe(2026, 12, 18, 15, 59)


@pytest.fixture
def timers(monkeypatch):
    units = {}
    monkeypatch.setattr(orchestrator, "schedule_reset", lambda t, root, *_: units.setdefault(t.unit_name(root), t))
    monkeypatch.setattr(orchestrator, "reset_active", lambda unit: unit in units)
    return units


@pytest.fixture
def waits():
    return []


def build(make_deps, monkeypatch, waits, now=BOOT, expires=EXPIRES, **kw):
    provider = kw.pop("codex", None) or FakeProvider(snap([credit("target", exp=expires)]))
    deps = make_deps(now, runner=FakeRunner(), codex=provider, client=MockRedemptionClient(), **kw)

    def wait(seconds):
        waits.append(seconds)
        deps.clock.t += timedelta(seconds=seconds)
    monkeypatch.setattr(orchestrator, "sleep", wait)
    return deps


@pytest.mark.parametrize("entry", ["boot", "late-timer"])
def test_missed_slot_plans_reset_without_hi(make_deps, monkeypatch, waits, timers, entry):
    deps = build(make_deps, monkeypatch, waits)
    if entry == "boot":
        assert cli.main(["run-startup"], deps) == 0
    else:       # 電腦從睡眠喚醒，timer 遲到
        assert run_scheduled(deps, allow_live=True)["result"] == "missed"
    [timer] = timers.values()
    assert (timer.expires_at, timer.next_trigger) == (EXPIRES, NEXT)
    assert not deps.runner.calls and not deps.codex_client.calls and not waits
    assert catch_up_resets(deps, allow_live=True)["reason"] == "此時段已補查過"


def test_nearly_expired_credit_is_redeemed_immediately_once(make_deps, monkeypatch, waits, timers):
    deps = build(make_deps, monkeypatch, waits, expires=BOOT + timedelta(minutes=3))
    for _ in range(2):
        catch_up_resets(deps, allow_live=True)
    assert [c for c, _ in deps.codex_client.calls] == ["target"] and not timers


def test_completed_slot_is_not_checked_again(make_deps, monkeypatch, waits, timers):
    deps = build(make_deps, monkeypatch, waits, now=SLOT)
    run_scheduled(deps, allow_live=True)
    seen = deps.codex_provider.n
    deps.clock.t = BOOT
    assert catch_up_resets(deps, allow_live=True)["result"] == "skipped"
    assert deps.codex_provider.n == seen


@pytest.mark.parametrize("fixed_run_happens", [True, False])
def test_boot_within_tolerance_gives_fixed_run_priority(make_deps, monkeypatch, waits, timers, fixed_run_happens):
    deps = build(make_deps, monkeypatch, waits, now=SLOT + timedelta(seconds=30))
    advance = orchestrator.sleep

    def wait(seconds):
        if fixed_run_happens:
            assert run_scheduled(deps, allow_live=True)["result"] == "success"
        advance(seconds)
    monkeypatch.setattr(orchestrator, "sleep", wait)
    rec = catch_up_resets(deps, allow_live=True)
    assert waits == [91] and len(timers) == 1
    assert rec["result"] == ("skipped" if fixed_run_happens else "success")


def test_running_fixed_slot_is_left_alone_but_interrupted_one_is_recovered(make_deps, monkeypatch, waits, timers, cfg):
    deps = build(make_deps, monkeypatch, waits)
    deps.store.claim_slot(slot_id(SLOT), "triggers", SLOT)
    with global_lock(cfg) as got:
        assert got
        assert catch_up_resets(deps, allow_live=True)["reason"] == "固定排程執行中"
    assert catch_up_resets(deps, allow_live=True)["result"] == "success" and len(timers) == 1


def test_network_failure_retries_only_failed_provider(make_deps, monkeypatch, waits, timers):
    flaky = FakeProvider(lambda n: CreditsSnapshot("codex", False, error="network") if n == 1
                         else snap([credit("target", exp=EXPIRES)]))
    deps = build(make_deps, monkeypatch, waits, codex=flaky)
    assert catch_up_resets(deps, allow_live=True)["result"] == "success"
    assert waits == [15] and len(timers) == 1 and deps.claude_provider.n == 1


def test_failed_catch_up_can_be_tried_again(make_deps, monkeypatch, waits, timers):
    down = FakeProvider(CreditsSnapshot("codex", False, error="network"))
    deps = build(make_deps, monkeypatch, waits, codex=down)
    assert cli.main(["run-startup"], deps) == 1
    assert waits == [15, 15]
    down.snap = snap([credit("target", exp=EXPIRES)])
    assert cli.main(["run-startup"], deps) == 0 and len(timers) == 1


@pytest.mark.parametrize("known, sends_hi", [
    (None, True), ((False, None, None), True), ((True, 1, EXPIRES), True), ((True, 1, PREV), True),
    ((True, 0, None), False), ((True, 1, NEXT + timedelta(days=3)), False)])
def test_expired_token_sends_hi_only_when_a_credit_may_expire(make_deps, monkeypatch, waits, timers, tmp_path,
                                                              known, sends_hi):
    deps = build(make_deps, monkeypatch, waits, codex=FakeProvider(snap([])))
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/.credentials.json").write_text(json.dumps({"claudeAiOauth": {"expiresAt": 1}}))
    if known:
        ok, count, nearest = known
        deps.store.save_snapshot("claude", ok, count, nearest, None)
    assert catch_up_resets(deps, allow_live=True)["result"] == "success"
    assert len(deps.runner.calls) == int(sends_hi) and deps.claude_provider.n == int(sends_hi)


def test_startup_still_catches_up_when_restore_crashes(make_deps, monkeypatch, waits, timers):
    deps = build(make_deps, monkeypatch, waits)
    monkeypatch.setattr(cli, "restore_resets", lambda d: (_ for _ in ()).throw(RuntimeError("boom")))
    assert cli.main(["run-startup"], deps) == 1 and len(timers) == 1
