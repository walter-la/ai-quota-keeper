"""重啟後一次性 Reset 排程的恢復。"""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from ai_quota_keeper import cli, orchestrator, reset_timer
from ai_quota_keeper.redemption.mock import MockRedemptionClient
from ai_quota_keeper.reset_timer import ResetTimer
from conftest import FakeProvider, credit, snap, tpe

SLOT = tpe(2026, 11, 17, 17, 10)
NEXT = tpe(2026, 11, 17, 22, 15)
EXPIRES = tpe(2026, 11, 17, 21, 0)
TIMER = ResetTimer("codex", EXPIRES, NEXT)


class Systemd:
    """只存在記憶體的 transient timer；reboot() 後全部消失。"""
    def __init__(self): self.units = {}
    def schedule(self, timer, root, now, env): self.units[timer.unit_name(root)] = timer
    def active(self, unit): return unit in self.units
    def reboot(self): self.units.clear()


@pytest.fixture
def systemd(monkeypatch):
    fake = Systemd()
    monkeypatch.setattr(orchestrator, "schedule_reset", fake.schedule)
    monkeypatch.setattr(orchestrator, "reset_active", fake.active)
    return fake


@pytest.fixture
def planned(make_deps, systemd):
    deps = make_deps(SLOT, codex=FakeProvider(snap([credit("target", exp=EXPIRES)])), client=MockRedemptionClient())
    orchestrator.run_scheduled(deps, allow_live=True)
    assert list(systemd.units.values()) == [TIMER]
    return deps


@pytest.mark.parametrize("boot", [SLOT + timedelta(hours=1), EXPIRES - timedelta(minutes=2)])
def test_lost_timer_is_restored_and_redeems_once(planned, systemd, boot):
    systemd.reboot()
    planned.clock.t = boot
    assert cli.main(["restore-resets"], planned) == 0
    assert list(systemd.units.values()) == [TIMER]
    assert not planned.codex_client.calls
    planned.clock.t = max(boot, TIMER.scheduled_at)
    assert orchestrator.run_reset_once(planned, TIMER)["result"] == "attempted"
    systemd.reboot()
    assert orchestrator.restore_resets(planned) == [] and not systemd.units
    assert len(planned.codex_client.calls) == 1


def test_existing_timer_is_left_alone(planned):
    assert orchestrator.restore_resets(planned) == []


def test_expired_timer_is_logged_and_forgotten(planned, systemd):
    systemd.reboot()
    planned.clock.t = EXPIRES
    assert orchestrator.restore_resets(planned)[0]["result"] == "skipped"
    assert not systemd.units and not planned.store.reset_timers()


def test_run_interrupted_by_restart_can_run_again(planned, systemd, cfg):
    planned.clock.t = TIMER.scheduled_at
    assert planned.store.claim_slot(TIMER.unit_name(cfg.root), "reset-once", planned.clock())
    systemd.reboot()
    planned.clock.t += timedelta(minutes=1)
    orchestrator.restore_resets(planned)
    assert orchestrator.run_reset_once(planned, TIMER)["result"] == "attempted"


def test_disabled_provider_is_not_restored(planned, systemd):
    systemd.reboot()
    planned.cfg = replace(planned.cfg, codex=replace(planned.cfg.codex, enabled=False))
    assert orchestrator.restore_resets(planned) == [] and not systemd.units


def test_failed_restore_is_kept_for_next_time(planned, systemd, monkeypatch):
    systemd.reboot()
    monkeypatch.setattr(orchestrator, "schedule_reset", lambda *_: (_ for _ in ()).throw(RuntimeError("no bus")))
    assert cli.main(["restore-resets"], planned) == 1
    assert len(planned.store.reset_timers()) == 1


@pytest.mark.parametrize("stdout, expected", [("active\ninactive\n", True), ("inactive\nactivating\n", True),
                                              ("inactive\ninactive\n", False)])
def test_reset_active_reads_both_units(monkeypatch, stdout, expected):
    monkeypatch.setattr(reset_timer.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=stdout))
    assert reset_timer.reset_active("u") is expected
