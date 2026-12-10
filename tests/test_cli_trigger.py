import json
import logging
from datetime import timedelta
from pathlib import Path

import pytest

from ai_quota_keeper import orchestrator, runner as R
from ai_quota_keeper.config import load_config
from ai_quota_keeper.models import CliStatus
from ai_quota_keeper.orchestrator import global_lock, run_scheduled, run_test_hi
from ai_quota_keeper.providers import claude as claude_p, codex as codex_p
from ai_quota_keeper.redemption.mock import MockRedemptionClient
from ai_quota_keeper.runner import ProcResult
from conftest import FakeProvider, FakeRunner, credit, snap, tpe

T = tpe(2026, 11, 17, 7, 0, 5)


def test_commands_match_spec(cfg):
    c = codex_p.build_command("/x/codex", cfg.codex, "none")
    assert c[:4] == ["/x/codex", "exec", "--model", "gpt-6-luna"]
    assert "model_reasoning_effort=none" in c and "read-only" in c and "--ephemeral" in c
    assert "--skip-git-repo-check" in c and c[-1] == "hi"
    k = claude_p.build_command("/x/claude", cfg.claude)
    assert k[:2] == ["/x/claude", "-p"] and "claude-haiku-5-5" in k and "low" in k
    assert k[k.index("--tools") + 1] == "" and "--no-session-persistence" in k
    assert k[k.index("--max-turns") + 1] == "1"


def test_both_succeed_isolated_workdirs(make_deps, cfg):
    r = FakeRunner()
    d = make_deps(T, runner=r)
    res = run_test_hi(d)
    assert [x.status for x in res] == [CliStatus.SUCCESS] * 2
    cwds = {Path(c[1]).name for c in r.calls}
    assert cwds == {"w1", "w2"}                     # 獨立空白工作目錄
    assert all(c[2] == 60 for c in r.calls)         # 預設逾時 60s


def test_codex_fail_does_not_affect_claude(make_deps):
    d = make_deps(T, runner=FakeRunner({"codex": ProcResult(1, "", "boom")}))
    res = {x.cli: x for x in run_test_hi(d)}
    assert res["codex"].status == CliStatus.FAILED and res["claude"].status == CliStatus.SUCCESS
    assert res["codex"].exit_code == 1


def test_claude_fail_does_not_affect_codex(make_deps):
    d = make_deps(T, runner=FakeRunner({"claude": ProcResult(2, "", "x")}))
    res = {x.cli: x for x in run_test_hi(d)}
    assert res["claude"].status == CliStatus.FAILED and res["codex"].status == CliStatus.SUCCESS


def test_exception_in_runner_isolated(make_deps):
    d = make_deps(T, runner=FakeRunner({"codex": RuntimeError("kaput")}))
    res = {x.cli: x for x in run_test_hi(d)}
    assert res["codex"].status == CliStatus.FAILED and res["claude"].status == CliStatus.SUCCESS


def test_cli_not_found(make_deps, tmp_path):
    d = make_deps(T)
    d.env = {"HOME": str(tmp_path / "nohome"), "PATH": "/nonexistent"}
    res = run_test_hi(d)
    assert all(x.status == CliStatus.NOT_FOUND for x in res)


def test_auth_failure(make_deps):
    d = make_deps(T, runner=FakeRunner({"claude": ProcResult(1, "", "Not logged in · Please run /login")}))
    assert {x.cli: x.status for x in run_test_hi(d)}["claude"] == CliStatus.AUTH_ERROR


def test_model_unsupported(make_deps):
    d = make_deps(T, runner=FakeRunner({"codex": ProcResult(1, "", "The model `gpt-6-luna` is not supported")}))
    assert {x.cli: x.status for x in run_test_hi(d)}["codex"] == CliStatus.MODEL_UNSUPPORTED


def test_timeout_status(make_deps):
    d = make_deps(T, runner=FakeRunner({"codex": ProcResult(None, "", "", timed_out=True)}))
    assert {x.cli: x.status for x in run_test_hi(d)}["codex"] == CliStatus.TIMEOUT


def test_effort_none_unsupported_falls_back_to_low(make_deps):
    seq = iter([ProcResult(1, "", "invalid value for reasoning effort: none"), ProcResult(0, "ok", "")])

    class R2(FakeRunner):
        def __call__(self, cmd, **kw):
            if Path(cmd[0]).name == "codex":
                self.calls.append((cmd, "", 0, None)); return next(seq)
            return super().__call__(cmd, **kw)
    d = make_deps(T, runner=R2())
    res = {x.cli: x for x in run_test_hi(d)}
    assert res["codex"].status == CliStatus.SUCCESS and res["codex"].effort == "low"


def test_real_subprocess_timeout_kills_process_group(tmp_path):
    import time
    t0 = time.time()
    res = R.subprocess_runner(["sh", "-c", "sleep 30 & sleep 30"], cwd=tmp_path, timeout=1)
    assert res.timed_out and time.time() - t0 < 10


def test_real_subprocess_not_found(tmp_path):
    assert R.subprocess_runner(["/no/such/bin"], cwd=tmp_path, timeout=1).not_found


def test_different_home_path_env(make_deps, tmp_path):
    bin2 = tmp_path / "other"; bin2.mkdir()
    for n in ("codex", "claude"):
        (bin2 / n).write_text("#!/bin/sh\n"); (bin2 / n).chmod(0o755)
    d = make_deps(T)
    d.env = {"HOME": str(tmp_path), "PATH": str(bin2)}
    r = FakeRunner(); d.runner = r
    run_test_hi(d)
    assert r.calls[0][0][0].startswith(str(bin2))
    assert str(bin2) in r.calls[0][3]["PATH"]


@pytest.mark.parametrize("name", ["codex", "claude"])
def test_local_launcher_precedes_nvm_and_path(make_deps, tmp_path, name):
    d = make_deps(T)
    launcher = tmp_path / ".local" / "bin" / name
    installed = tmp_path / "installed-cli"
    installed.write_text("#!/bin/sh\n")
    installed.chmod(0o755)
    launcher.parent.mkdir(exist_ok=True)
    launcher.unlink(missing_ok=True)
    launcher.symlink_to(installed)
    nvm = tmp_path / ".nvm" / "versions" / "node" / "v22.16.0" / "bin" / name
    nvm.parent.mkdir(parents=True)
    nvm.symlink_to(installed)

    assert R.find_executable(name, d.env) == str(launcher)
    launcher.unlink()
    assert R.find_executable(name, d.env) == str(nvm)
    launcher.symlink_to(tmp_path / "missing-cli")
    assert R.find_executable(name, d.env) == str(nvm)


@pytest.mark.parametrize("name, provider", [("codex", codex_p), ("claude", claude_p)])
def test_run_hi_falls_back_when_local_cli_cannot_start(make_deps, tmp_path, name, provider):
    d = make_deps(T)
    launcher = tmp_path / ".local" / "bin" / name
    launcher.write_text("#!/no/such/interpreter\n")
    launcher.chmod(0o755)
    nvm = tmp_path / ".nvm" / "versions" / "node" / "v22.16.0" / "bin" / name
    nvm.parent.mkdir(parents=True)
    nvm.write_text("#!/bin/sh\nexit 0\n")
    nvm.chmod(0o755)
    options = dict(cwd=tmp_path, timeout=1, env=d.env, runner=R.subprocess_runner, now=d.clock)
    spec = getattr(d.cfg, name)

    result = provider.run_hi(spec, **options)
    assert result.status == CliStatus.SUCCESS and result.command[0] == str(nvm)

    launcher.write_text("#!/bin/sh\necho unauthorized >&2\nexit 1\n")
    result = provider.run_hi(spec, **options)
    assert result.status == CliStatus.AUTH_ERROR and result.command[0] == str(launcher)


# ---- 排程層：去重、missed、鎖、復原 ----
def test_duplicate_slot_not_run_twice(make_deps):
    r = FakeRunner(); d = make_deps(T, runner=r)
    a = run_scheduled(d); n = len(r.calls)
    b = run_scheduled(d)
    assert a["result"] == "success" and b["result"] == "skipped" and len(r.calls) == n


def test_missed_slot_is_not_backfilled(make_deps):
    r = FakeRunner(); d = make_deps(tpe(2026, 11, 17, 7, 10), runner=r)
    rec = run_scheduled(d)
    assert rec["result"] == "missed" and not r.calls


@pytest.mark.parametrize("earlier, due, following, expires", [
    pytest.param(tpe(2026, 11, 17, 12, 5), tpe(2026, 11, 17, 17, 10),
                 tpe(2026, 11, 17, 22, 15), tpe(2026, 11, 17, 21, 0), id="between-triggers"),
    pytest.param(tpe(2026, 11, 17, 12, 5), tpe(2026, 11, 17, 17, 10),
                 tpe(2026, 11, 17, 22, 15), tpe(2026, 11, 17, 22, 15), id="daytime-boundary"),
    pytest.param(tpe(2026, 11, 17, 17, 10), tpe(2026, 11, 17, 22, 15),
                 tpe(2026, 11, 18, 7, 0), tpe(2026, 11, 17, 22, 15, 1), id="after-evening-trigger"),
    pytest.param(tpe(2026, 11, 17, 17, 10), tpe(2026, 11, 17, 22, 15),
                 tpe(2026, 11, 18, 7, 0), tpe(2026, 11, 18, 7, 0), id="overnight-boundary"),
])
def test_scheduled_handles_both_providers_at_last_slot(make_deps, monkeypatch, earlier, due, following, expires):
    codex = FakeProvider(snap([credit("codex-coupon", exp=expires)]))
    claude = FakeProvider(snap([
        credit("claude-coupon", exp=expires, rtype="claudeLimitReset", provider="claude"),
    ], provider="claude"))
    codex_client = MockRedemptionClient()
    claude_client = MockRedemptionClient()
    deps = make_deps(earlier, codex=codex, claude=claude, client=codex_client)
    deps.claude_client = claude_client
    timers = []
    monkeypatch.setattr(orchestrator, "schedule_reset", lambda timer, *_: timers.append(timer))

    early_run = run_scheduled(deps, allow_live=True)
    assert early_run["result"] == "success"
    assert early_run["next_trigger"] == due.isoformat()
    assert not codex_client.calls and not claude_client.calls
    assert not timers

    deps.clock.t = due
    due_run = run_scheduled(deps, allow_live=True)
    assert due_run["result"] == "success"
    assert due_run["next_trigger"] == following.isoformat()
    if expires > due + timedelta(minutes=5):
        assert not codex_client.calls and not claude_client.calls
        assert [timer.provider for timer in timers] == ["codex", "claude"]
        deps.clock.t = expires - timedelta(minutes=5)
        for timer in timers:
            assert timer.next_trigger == following
            assert orchestrator.run_reset_once(deps, timer)["result"] == "attempted"
    else:
        assert not timers
    assert [credit_id for credit_id, _ in codex_client.calls] == ["codex-coupon"]
    assert [credit_id for credit_id, _ in claude_client.calls] == ["claude-coupon"]


def test_global_lock_prevents_overlap(make_deps, cfg):
    r = FakeRunner(); d = make_deps(T, runner=r)
    with global_lock(cfg) as got:
        assert got
        rec = run_scheduled(d)
    assert rec["result"] == "skipped" and not r.calls


def test_crashed_run_recoverable(make_deps, store):
    from datetime import timedelta
    r = FakeRunner(); d = make_deps(T, runner=r)
    old = (T - timedelta(hours=1)).astimezone()
    assert store.claim_slot("2026-11-17T07:00+08:00", "triggers", old)   # 模擬異常結束留下 started
    assert run_scheduled(d)["result"] == "success"                        # 逾時未完成 → 接手


def test_fresh_started_slot_blocks(make_deps, store):
    d = make_deps(T, runner=FakeRunner())
    assert store.claim_slot("2026-11-17T07:00+08:00", "triggers", T)
    assert run_scheduled(d)["result"] == "skipped"


def test_record_contains_required_fields(make_deps, cfg):
    d = make_deps(T, runner=FakeRunner())
    rec = run_scheduled(d)
    for k in ("date_taipei", "now_taipei", "now_utc", "trigger_taipei", "next_trigger", "cli", "credits"):
        assert k in rec
    assert rec["trigger_taipei"].startswith("2026-11-17T07:00:00+08:00")
    c = rec["cli"]["codex"]
    for k in ("model", "effort", "started_at", "finished_at", "duration_s", "exit_code"):
        assert k in c
    assert (cfg.logs_dir / "trigger.jsonl").exists()


@pytest.mark.parametrize("enabled", ["codex", "claude"])
def test_only_enabled_provider_triggers_and_redeems(make_deps, cfg, enabled, caplog):
    disabled = "codex" if enabled == "claude" else "claude"
    (cfg.root / "config.toml").write_text(f"[{disabled}]\nenabled = false\n")
    exp = T + timedelta(minutes=2)
    codex = FakeProvider(snap([credit("codex-coupon", exp=exp)]))
    claude = FakeProvider(snap([credit("claude-coupon", exp=exp, rtype="claudeLimitReset",
                                      provider="claude")], provider="claude"))
    deps = make_deps(T, codex=codex, claude=claude, client=MockRedemptionClient())
    deps.claude_client = MockRedemptionClient()
    deps.cfg = load_config(cfg.root)
    assert deps.cfg.enabled_providers == (enabled,)

    with caplog.at_level(logging.INFO, logger="ai_quota_keeper"):
        assert run_scheduled(deps, allow_live=True)["result"] == "success"
    events = (cfg.logs_dir / "trigger.jsonl").read_text().splitlines()
    assert len(events) == 1
    record = json.loads(events[0])
    for phase in ("cli", "credits"):
        assert list(record[phase]) == [enabled]
        assert record[phase][enabled]["provider_name"] == enabled.capitalize()
    assert f"[{enabled.capitalize()}] {CliStatus.SUCCESS.value}" in caplog.text
    assert f"[{enabled.capitalize()}] 兌換嘗試" in caplog.text
    assert f"[{disabled.capitalize()}]" not in caplog.text
    assert [row["cli"] for row in deps.store.recent_runs()] == [enabled]
    assert [row["provider"] for row in deps.store.redemptions()] == [enabled]
    assert deps.store.get_snapshot(disabled) is None
    assert getattr(deps, f"{disabled}_provider").n == 0
    assert [result.cli for result in run_test_hi(deps)] == [enabled]


def test_no_enabled_providers_leave_no_scheduled_records(make_deps, cfg):
    (cfg.root / "config.toml").write_text("[codex]\nenabled = false\n[claude]\nenabled = false\n")
    deps = make_deps(T)
    deps.cfg = load_config(cfg.root)
    assert run_scheduled(deps, allow_live=True)["result"] == "skipped"
    assert not deps.runner.calls
    assert not deps.store.recent_runs()
    assert not cfg.logs_dir.exists()
    assert not cfg.lock_path.exists()


def test_credit_query_failure_does_not_break_hi(make_deps):
    class Boom:
        redemption_support = "x"
        def fetch_credits(self): raise RuntimeError("down")
    d = make_deps(T, runner=FakeRunner(), codex=Boom(), claude=Boom())
    rec = run_scheduled(d)
    assert rec["result"] == "success" and "error" in rec["credits"]["codex"]
