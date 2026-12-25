"""憑證過期時，先由 Claude CLI 更新憑證，再查券與兌換。"""
import json
from datetime import timedelta

import pytest

from ai_quota_keeper import orchestrator
from ai_quota_keeper.models import CreditsSnapshot
from ai_quota_keeper.redemption.mock import MockRedemptionClient
from ai_quota_keeper.reset_timer import ResetTimer
from ai_quota_keeper.runner import ProcResult
from conftest import FakeRunner, credit, snap, tpe

SLOT = tpe(2026, 12, 25, 12, 5)
NEXT = tpe(2026, 12, 25, 17, 10)
EXPIRES = tpe(2026, 12, 25, 15, 59)
TIMER = ResetTimer("claude", EXPIRES, NEXT)


class Login:
    """模擬憑證檔：CLI 成功時更新到期時間，憑證無效時查券失敗。"""
    redemption_support = "supported"

    def __init__(self, home, expires_at, coupon_expiry=EXPIRES, cli_ok=True):
        self.path = home / ".claude" / ".credentials.json"
        self.path.parent.mkdir()
        self.write(expires_at)
        self.coupon_expiry, self.cli_ok = coupon_expiry, cli_ok
        self.runner = FakeRunner()
        self.deps = None

    def write(self, expires_at):
        self.path.write_text(json.dumps({"claudeAiOauth": {"expiresAt": expires_at.timestamp() * 1000}}))

    def run(self, cmd, **kw):
        self.runner(cmd, **kw)
        if not cmd[0].endswith("claude"):
            return ProcResult(0, "ok", "")
        if not self.cli_ok:
            return ProcResult(1, "", "network down")
        self.write(self.deps.clock() + timedelta(hours=8))
        return ProcResult(0, "{}", "")

    def fetch_credits(self):
        exp = json.loads(self.path.read_text())["claudeAiOauth"]["expiresAt"] / 1000
        if exp < self.deps.clock().timestamp():
            return CreditsSnapshot("claude", False, error="憑證已過期")
        return snap([credit("coupon", exp=self.coupon_expiry, rtype="claudeLimitReset", provider="claude")],
                    provider="claude")

    @property
    def names(self):
        return [call[0][0].rsplit("/", 1)[1] for call in self.runner.calls]


@pytest.fixture
def start(make_deps, tmp_path):
    def _start(now, token_expiry, **kw):
        login = Login(tmp_path, token_expiry, **kw)
        deps = make_deps(now, runner=login.run, claude=login)
        deps.claude_client = MockRedemptionClient()
        login.deps = deps
        return login, deps
    return _start


@pytest.mark.parametrize("token_expiry", [tpe(2026, 12, 25, 15, 0), TIMER.scheduled_at + timedelta(seconds=30)])
def test_once_refreshes_expired_token_then_redeems(start, token_expiry):
    login, deps = start(TIMER.scheduled_at, token_expiry)
    rec = orchestrator.run_reset_once(deps, TIMER)
    assert rec["result"] == "attempted" and rec["token_refresh"]["status"] == "SUCCESS"
    assert login.names == ["claude"]
    assert [c for c, _ in deps.claude_client.calls] == ["coupon"]


def test_once_with_valid_token_sends_no_hi(start):
    login, deps = start(TIMER.scheduled_at, NEXT)
    rec = orchestrator.run_reset_once(deps, TIMER)
    assert rec["result"] == "attempted" and "token_refresh" not in rec and not login.names


def test_once_refresh_failure_does_not_redeem(start, monkeypatch):
    login, deps = start(TIMER.scheduled_at, SLOT, cli_ok=False)
    waits = []
    monkeypatch.setattr(orchestrator, "sleep", waits.append)
    rec = orchestrator.run_reset_once(deps, TIMER)
    assert rec["result"] == "failed" and rec["token_refresh"]["status"] == "FAILED"
    assert login.names == ["claude"] * 3 and waits == [15, 15] and not deps.claude_client.calls


def test_once_retries_until_network_is_ready(start, monkeypatch):
    login, deps = start(TIMER.scheduled_at, SLOT, cli_ok=False)

    def network_up(seconds):
        deps.clock.t += timedelta(seconds=seconds)
        login.cli_ok = True
    monkeypatch.setattr(orchestrator, "sleep", network_up)
    rec = orchestrator.run_reset_once(deps, TIMER)
    assert rec["result"] == "attempted" and rec["lookup_attempts"] == 2
    assert len(deps.claude_client.calls) == 1


def test_once_does_not_wait_past_expiry(start):
    login, deps = start(EXPIRES - timedelta(seconds=15), SLOT, cli_ok=False)
    assert orchestrator.run_reset_once(deps, TIMER)["lookup_attempts"] == 1


def test_fixed_slot_refreshes_first_and_sends_one_hi(start, monkeypatch):
    login, deps = start(SLOT, SLOT - timedelta(hours=1))
    timers = []
    monkeypatch.setattr(orchestrator, "schedule_reset", lambda timer, *_: timers.append(timer))
    rec = orchestrator.run_scheduled(deps, allow_live=True)
    assert rec["result"] == "success" and rec["credits"]["claude"]["ok"]
    assert timers == [TIMER]
    assert sorted(login.names) == ["claude", "codex"] and set(rec["cli"]) == {"claude", "codex"}


def test_missing_login_is_not_treated_as_expired(tmp_path):
    from ai_quota_keeper.providers.claude import token_expired
    assert not token_expired(tmp_path, SLOT)
