import json
from dataclasses import replace
from datetime import time, timedelta
from types import SimpleNamespace

import pytest

from ai_quota_keeper import cli, orchestrator, reset_timer
from ai_quota_keeper.redemption.mock import MockRedemptionClient
from ai_quota_keeper.reset_timer import ResetTimer
from conftest import FakeProvider, FakeRunner, credit, snap, tpe

SLOT = tpe(2026, 11, 17, 17, 10)
NEXT = tpe(2026, 11, 17, 22, 15)
EXPIRES = tpe(2026, 11, 17, 21, 0).replace(microsecond=123456)
TIMER = ResetTimer("codex", EXPIRES, NEXT)


def test_fixed_slot_redeems_imminent_and_records_each_timer(make_deps, monkeypatch, capsys):
    provider = FakeProvider(snap([
        credit("immediate", exp=SLOT + timedelta(minutes=5)),
        credit("same-one", exp=EXPIRES),
        credit("same-two", exp=EXPIRES),
        credit("boundary", exp=NEXT),
        credit("after-next", exp=NEXT + timedelta(seconds=1)),
    ]))
    client = MockRedemptionClient()
    deps = make_deps(SLOT, codex=provider, client=client)
    registered = []

    def register(timer, *_):
        registered.append(timer)
        if timer.expires_at == NEXT:
            raise RuntimeError("test timer failure")

    monkeypatch.setattr(orchestrator, "schedule_reset", register)
    assert cli.main(["run-scheduled"], deps) == 0
    assert [timer.expires_at for timer in registered] == [EXPIRES, NEXT]
    assert [credit_id for credit_id, _ in client.calls] == ["immediate"]
    capsys.readouterr()

    assert cli.main(["logs", "--resets"], deps) == 0
    entries = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [entry["event"] for entry in entries] == ["reset_timer", "reset_timer", "scheduled_run"]
    assert [entry["provider_name"] for entry in entries[:2]] == ["Codex", "Codex"]
    assert entries[0]["result"] == "scheduled" and len(entries[0]["credits"]) == 2
    assert entries[0]["scheduled_at"] == (EXPIRES - timedelta(minutes=5)).isoformat()
    assert entries[1]["result"] == "failed" and entries[1]["reason"] == "test timer failure"
    assert entries[2]["credits"]["codex"]["attempts"][0]["outcome"] == "reset"


@pytest.mark.parametrize("offset", [-timedelta(microseconds=1), timedelta(0), timedelta(seconds=1),
                                    timedelta(minutes=5)])
def test_once_uses_actual_clock_and_never_runs_hi(make_deps, monkeypatch, offset):
    runner = FakeRunner()
    provider = FakeProvider(snap([credit("target", exp=EXPIRES)]))
    client = MockRedemptionClient()
    deps = make_deps(TIMER.scheduled_at + offset, runner=runner, codex=provider, client=client)
    waits = []

    def advance(seconds):
        assert provider.n == 0
        waits.append(seconds)
        deps.clock.t += timedelta(seconds=seconds)

    monkeypatch.setattr(orchestrator, "sleep", advance)
    rec = orchestrator.run_reset_once(deps, TIMER)
    assert not runner.calls
    assert waits == ([0.000001] if offset < timedelta(0) else [])
    if offset == timedelta(minutes=5):
        assert rec["result"] == "skipped" and rec["reason"] == "券已到期"
        assert provider.n == 0 and not client.calls
    else:
        assert rec["result"] == "attempted" and client.calls[0][0] == "target"
        assert orchestrator.run_reset_once(deps, TIMER)["reason"] == "此一次性排程已執行過"
        assert len(client.calls) == 1


def test_once_checks_fresh_snapshot_and_preserves_other_expiries(make_deps, capsys):
    provider = FakeProvider(snap([credit("original", exp=EXPIRES)]))
    client = MockRedemptionClient()
    deps = make_deps(TIMER.scheduled_at + timedelta(seconds=2), codex=provider, client=client)
    provider.fetch_credits()
    # 手動兌換後，原券消失。晚一秒到期的券已有自己的排程。
    provider.snap = snap([credit("other", exp=EXPIRES + timedelta(seconds=1)),
                          credit("later", exp=NEXT + timedelta(seconds=1))])
    assert cli.main(["run-reset-once", "codex", EXPIRES.isoformat(), NEXT.isoformat()], deps) == 0
    assert not client.calls and provider.n == 2
    assert "找不到該到期時間" in capsys.readouterr().out
    assert cli.main(["logs", "--resets"], deps) == 0
    entries = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [entry["result"] for entry in entries] == ["started", "skipped"]
    assert [entry["provider_name"] for entry in entries] == ["Codex", "Codex"]


def test_once_respects_changed_fixed_schedule(make_deps):
    provider = FakeProvider(snap([credit("target", exp=EXPIRES)]))
    deps = make_deps(TIMER.scheduled_at, codex=provider, client=MockRedemptionClient())
    deps.cfg = replace(deps.cfg, triggers=(time(17, 10), time(20, 58)))
    rec = orchestrator.run_reset_once(deps, TIMER)
    assert rec["result"] == "skipped" and "目前的下一班" in rec["reason"]
    assert provider.n == 0


def test_preexisting_timer_for_disabled_provider_exits_without_records(make_deps, cfg, capsys):
    provider = FakeProvider(snap([credit("target", exp=EXPIRES)]))
    client = MockRedemptionClient()
    deps = make_deps(TIMER.scheduled_at, codex=provider, client=client)
    deps.cfg = replace(deps.cfg, codex=replace(deps.cfg.codex, enabled=False))
    assert cli.main(["run-reset-once", "codex", EXPIRES.isoformat(), NEXT.isoformat()], deps) == 0
    assert provider.n == 0 and not client.calls
    assert not deps.store.redemptions()
    assert not cfg.logs_dir.exists()
    assert not capsys.readouterr().out


def test_systemd_command_keeps_precision_and_uses_reset_only(tmp_path, monkeypatch):
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(reset_timer.subprocess, "run", run)
    reset_timer.schedule_reset(TIMER, tmp_path, SLOT, {"PATH": "/usr/bin"})
    reset_timer.schedule_reset(TIMER, tmp_path, TIMER.scheduled_at - timedelta(microseconds=1), {})
    assert "--on-calendar=2026-11-17 12:55:00.123456 UTC" in commands[0]
    assert "--on-active=1000us" in commands[1]
    assert commands[0][-5:] == ["ai_quota_keeper", "run-reset-once", "codex",
                               EXPIRES.isoformat(), NEXT.isoformat()]
