"""固定排程與一次性 Reset 的執行流程。"""
from __future__ import annotations

import fcntl
import logging
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import sleep
from typing import Callable, Iterator

from .config import Config
from .logging_setup import write_jsonl
from .models import CliResult, CliStatus, CreditsSnapshot
from .providers import claude as claude_p
from .providers import codex as codex_p
from .providers.reset_protocol import ResetProvider
from .redemption.client import DryRunClient, RedemptionClient
from .redemption.policy import evaluate
from .redemption.service import RedemptionReport, run_redemption
from .reset_timer import ResetTimer, reset_active, schedule_reset
from .runner import CommandRunner, resolve_env, subprocess_runner
from .scheduler import current_slot, next_trigger, slot_id, system_clock
from .state_store import StateStore

log = logging.getLogger("ai_quota_keeper")

# 一次性排程與錯過班次後的補查都只有一次機會，且 WSL 剛開機時網路可能尚未就緒，因此查券失敗時短暫重試。
LOOKUP_ATTEMPTS = 3
LOOKUP_RETRY_DELAY = timedelta(seconds=15)


@contextmanager
def _file_lock(path: Path, *, blocking: bool) -> Iterator[bool]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def global_lock(cfg: Config):
    """固定排程互斥（防止 Linux timer 與 Windows 喚起同時執行）。"""
    return _file_lock(cfg.lock_path, blocking=False)


def _reset_lock(cfg: Config):
    return _file_lock(cfg.data_dir / "reset.lock", blocking=True)


@dataclass
class Deps:
    cfg: Config
    store: StateStore
    runner: CommandRunner = subprocess_runner
    clock: Callable[[], datetime] = system_clock
    env: dict[str, str] = field(default_factory=resolve_env)
    codex_provider: ResetProvider | None = None
    claude_provider: ResetProvider | None = None
    codex_client: RedemptionClient | None = None   # None → 依 mode 決定
    claude_client: RedemptionClient | None = None

    def codex_prov(self) -> ResetProvider:
        return self.codex_provider or codex_p.CodexResetProvider(self.env, self.cfg.workdir_codex)

    def claude_prov(self) -> ResetProvider:
        return self.claude_provider or claude_p.ClaudeResetProvider(Path(self.env["HOME"]), version=claude_p.detect_version(self.env))

    def credit_providers(self) -> Iterator[tuple[str, Callable[[], ResetProvider]]]:
        for name, factory in (("codex", self.codex_prov), ("claude", self.claude_prov)):
            if name in self.cfg.enabled_providers:
                yield name, factory


def _trigger_clis(d: Deps, slot: str | None, source: str, only: tuple[str, ...] | None = None) -> list[CliResult]:
    """各啟用的 CLI 獨立執行。`only` 可限定要執行的 CLI。"""
    cfg, out = d.cfg, []
    jobs = [("codex", lambda: codex_p.run_hi(cfg.codex, cwd=cfg.workdir_codex,
                                             timeout=cfg.cli_timeout_seconds, env=d.env,
                                             runner=d.runner, now=d.clock), cfg.codex),
            ("claude", lambda: claude_p.run_hi(cfg.claude, cwd=cfg.workdir_claude,
                                               timeout=cfg.cli_timeout_seconds, env=d.env,
                                               runner=d.runner, now=d.clock), cfg.claude)]
    for name, job, spec in jobs:
        if not spec.enabled or (only is not None and name not in only):
            continue
        try:
            r = job()
        except Exception as e:  # noqa: BLE001
            t = d.clock()
            r = CliResult(name, CliStatus.FAILED, spec.model, spec.effort, t, t, None, [],
                          error=f"內部例外 {type(e).__name__}: {e}")
        d.store.add_run(slot, name, r.status.value, r.model, r.effective_effort or r.effort,
                        r.started_at, r.finished_at, r.exit_code, r.error, source)
        lvl = logging.INFO if r.status == CliStatus.SUCCESS else logging.ERROR
        log.log(lvl, "[%s] %s model=%s effort=%s exit=%s %.1fs %s", name.capitalize(), r.status.value,
                r.effective_model or r.model, r.effective_effort or r.effort, r.exit_code,
                r.duration_s, r.error or "")
        out.append(r)
    return out


def _refresh_claude_token(d: Deps, slot: str, source: str) -> list[CliResult]:
    """憑證過期時查券必定失敗，因此先送一次 Claude hi，由 CLI 自行更新憑證。未過期則不執行。"""
    if not d.cfg.claude.enabled or not claude_p.token_expired(Path(d.env["HOME"]), d.clock()):
        return []
    log.info("[Claude] 憑證已過期，先送出 hi 由 CLI 更新")
    return _trigger_clis(d, slot, source, only=("claude",))


def _account_ok(store: StateStore, snap: CreditsSnapshot) -> bool:
    if not snap.ok or not snap.account_id_hash:
        return True
    pinned = store.get_meta(f"account:{snap.provider}")
    if pinned is None:
        store.set_meta(f"account:{snap.provider}", snap.account_id_hash)
        return True
    return pinned == snap.account_id_hash


def _fmt(dt: datetime | None, cfg: Config) -> str | None:
    return dt.astimezone(cfg.tz).isoformat(timespec="seconds") if dt else None


def run_scheduled(d: Deps, mode: str = "production", allow_live: bool = False) -> dict:
    """執行固定時段，並記錄已啟用模型的執行結果。"""
    cfg = d.cfg
    if not cfg.enabled_providers:
        return {"result": "skipped", "reason": "所有模型觸發已停用"}
    now = d.clock()
    slot_dt, in_tol = current_slot(now, cfg.triggers, cfg.tz, cfg.tolerance_seconds)
    sid = slot_id(slot_dt)
    nxt = next_trigger(slot_dt, cfg.triggers, cfg.tz)
    rec: dict = {"event": "scheduled_run", "slot": sid, "mode": mode,
                 "date_taipei": now.astimezone(cfg.tz).date().isoformat(),
                 "now_taipei": _fmt(now, cfg), "now_utc": now.astimezone(timezone.utc).isoformat(
                     timespec="seconds"),
                 "trigger_taipei": _fmt(slot_dt, cfg), "next_trigger": _fmt(nxt, cfg)}
    if not in_tol:
        rec["result"] = "missed"
        rec["reason"] = f"延遲超過容許值 {cfg.tolerance_seconds}s，不補跑"
        d.store.claim_slot(sid, "missed", now)
        log.warning("時段 %s missed：%s", sid, rec["reason"])
        write_jsonl(cfg.logs_dir, rec)
        # hi 不補跑，但券仍要補查，否則下一班前到期的券會被錯過。
        catch_up_resets(d, mode, allow_live)
        return rec
    with global_lock(cfg) as got:
        if not got:
            rec.update(result="skipped", reason="另一個執行程序持有全域鎖")
            log.warning("時段 %s skipped：全域鎖被占用", sid)
            write_jsonl(cfg.logs_dir, rec)
            return rec
        if not d.store.claim_slot(sid, "triggers", now):
            rec.update(result="skipped", reason="此時段已執行過（去重）")
            log.warning("時段 %s skipped：重複執行", sid)
            write_jsonl(cfg.logs_dir, rec)
            return rec
        try:
            # 若已為了更新憑證送過 Claude hi，這一班不再重複送。
            refreshed = _refresh_claude_token(d, sid, "scheduled")
            with _reset_lock(cfg):
                rec["credits"] = _credits_phase(d, sid, nxt, mode, allow_live)
            results = _trigger_clis(d, sid, "scheduled", only=("codex",) if refreshed else None) + refreshed
            rec["cli"] = {r.cli: _cli_rec(r, cfg) for r in results}
            ok = all(r.status == CliStatus.SUCCESS for r in results)
            rec["result"] = "success" if ok else "partial_failure"
            rec["errors"] = [f"{r.cli.capitalize()}: {r.error}" for r in results if r.error]
            d.store.finish_slot(sid, "triggers", "done" if ok else "failed")
        except BaseException:
            d.store.finish_slot(sid, "triggers", "crashed")
            raise
    write_jsonl(cfg.logs_dir, rec)
    return rec


def _cli_rec(r: CliResult, cfg: Config) -> dict:
    return {"provider_name": r.cli.capitalize(), "status": r.status.value, "model": r.effective_model or r.model,
            "effort": r.effective_effort or r.effort, "exit_code": r.exit_code,
            "started_at": _fmt(r.started_at, cfg), "finished_at": _fmt(r.finished_at, cfg),
            "duration_s": round(r.duration_s, 2), "error": r.error}


def _redemption_client(d: Deps, provider: str, prov: ResetProvider, live: bool) -> RedemptionClient:
    if provider == "codex":
        if d.codex_client is not None:
            return d.codex_client
        if live:
            from .appserver import codex_transport_factory
            from .redemption.client import LiveRedemptionClient
            from .runner import find_executable, with_node_path
            exe = find_executable("codex", d.env) or "codex"
            transport = codex_transport_factory(exe, with_node_path(d.env, exe), str(d.cfg.workdir_codex))
            return LiveRedemptionClient(transport, mode="production", allow_live=True)
    else:
        if d.claude_client is not None:
            return d.claude_client
        if live:
            from .redemption.client import ClaudeRedemptionClient
            return ClaudeRedemptionClient(prov, mode="production", allow_live=True,
                                          version=claude_p.detect_version(d.env))
    return DryRunClient()


def _plan_resets(d: Deps, provider: str, snap: CreditsSnapshot, nxt: datetime) -> dict[ResetTimer, list[str]]:
    plans: dict[ResetTimer, list[str]] = {}
    for decision in evaluate(snap, d.clock(), nxt):
        if (decision.schedule_at is not None and decision.expires_at is not None
                and not d.store.credit_done(provider, decision.credit_id)):
            timer = ResetTimer(provider, decision.expires_at, nxt)
            plans.setdefault(timer, []).append(decision.credit_id)
    return plans


def _register_reset(d: Deps, timer: ResetTimer, credit_ids: list[str], slot: str) -> None:
    d.store.save_reset_timer(timer.unit_name(d.cfg.root), timer.provider, timer.expires_at, timer.next_trigger)
    _start_timer(d, timer, {"event": "reset_timer", "slot": slot,
                            "credits": [credit_id[-6:] for credit_id in credit_ids]})


def _start_timer(d: Deps, timer: ResetTimer, extra: dict) -> dict:
    cfg = d.cfg
    rec = {
        **extra, "provider": timer.provider, "provider_name": timer.provider.capitalize(),
        "unit": timer.unit_name(cfg.root),
        "expires_at": timer.expires_at.astimezone(cfg.tz).isoformat(),
        "scheduled_at": timer.scheduled_at.astimezone(cfg.tz).isoformat(), "next_trigger": _fmt(timer.next_trigger, cfg),
    }
    try:
        now = d.clock()
        if now >= timer.expires_at:
            rec.update(result="skipped", reason="建立一次性排程前券已到期")
        elif reset_active(rec["unit"]):
            rec.update(result="scheduled", reason="排程已存在")
        else:
            schedule_reset(timer, cfg.root, now, d.env)
            rec["result"] = "scheduled"
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        rec.update(result="failed", reason=str(exc))
    write_jsonl(cfg.logs_dir, rec)
    logger = log.warning if rec["result"] != "scheduled" else log.info
    logger("[%s] Reset 排程 %s %s → %s %s", timer.provider.capitalize(), rec["unit"], rec["scheduled_at"],
           rec["result"], rec.get("reason", ""))
    return rec


def restore_resets(d: Deps) -> list[dict]:
    """WSL 或 systemd 使用者管理員重啟後，重建尚未執行的一次性排程。本身不查券、不兌換。"""
    out = []
    with _reset_lock(d.cfg):
        for row in d.store.reset_timers():
            unit, provider = row["unit"], row["provider"]
            timer = ResetTimer(provider, datetime.fromisoformat(row["expires_at"]),
                               datetime.fromisoformat(row["next_trigger"]))
            if d.clock() < timer.expires_at and (provider not in d.cfg.enabled_providers or reset_active(unit)):
                continue
            # 執行到一半被重啟中斷時，不等待一般的接手時間，以免券先到期。
            d.store.release_started_slot(unit, "reset-once")
            out.append(_start_timer(d, timer, {"event": "reset_timer", "slot": "restore"}))
            if out[-1]["result"] == "skipped":
                d.store.delete_reset_timer(unit)
    return out


def _lookup_needs_token(store: StateStore, nxt: datetime) -> bool:
    """最近一次查到的 Claude 券是否可能在 nxt 前到期。無法判斷時為 True。"""
    s = store.get_snapshot("claude")
    if s is None or not s["ok"]:
        return True
    return s["nearest_expiry"] is not None and datetime.fromisoformat(s["nearest_expiry"]) <= nxt


def catch_up_resets(d: Deps, mode: str = "production", allow_live: bool = False) -> dict:
    """固定班次錯過後只補查 Reset 券：即將到期的直接兌換，其餘補排一次性排程。每班最多成功補查一次。"""
    cfg = d.cfg
    slot_dt, in_tol = current_slot(d.clock(), cfg.triggers, cfg.tz, cfg.tolerance_seconds)
    sid = slot_id(slot_dt)
    if in_tol and d.store.slot_status(sid, "triggers") is None:
        # 這一班仍可能由 timer 或 Windows 備援準時啟動，等容許時間結束再判斷。
        deadline = slot_dt + timedelta(seconds=cfg.tolerance_seconds + 1)
        sleep((deadline - d.clock()).total_seconds())
    status = d.store.slot_status(sid, "triggers")
    if status in ("done", "failed"):
        return {"result": "skipped", "reason": "此時段已執行過"}
    if status == "started":
        with global_lock(cfg) as idle:      # 只確認是否仍在執行，不持有，以免擋住下一班
            if not idle:
                return {"result": "skipped", "reason": "固定排程執行中"}
    if d.store.slot_status(sid, "catch-up") == "done":
        return {"result": "skipped", "reason": "此時段已補查過"}
    nxt = next_trigger(slot_dt, cfg.triggers, cfg.tz)
    rec: dict = {"event": "catch_up", "slot": sid, "started_at": _fmt(d.clock(), cfg),
                 "next_trigger": _fmt(nxt, cfg), "credits": {}}
    pending = set(cfg.enabled_providers)
    if "claude" in pending and claude_p.token_expired(Path(d.env["HOME"]), d.clock()) \
            and not _lookup_needs_token(d.store, nxt):
        # 更新憑證需要送 hi，會開始新的 5 小時視窗；已知沒有券快到期時不值得。
        pending.discard("claude")
        rec["credits"]["claude"] = {"provider_name": "Claude", "note": "憑證已過期，且已知的券都不會在下一班前到期，不補查"}
    d.store.claim_slot(sid, "catch-up", d.clock())
    for attempt in range(1, LOOKUP_ATTEMPTS + 1):
        if not pending:
            break
        if "claude" in pending:
            refreshed = _refresh_claude_token(d, sid, "catch-up")
            if refreshed:
                rec["token_refresh"] = _cli_rec(refreshed[0], cfg)
        with _reset_lock(cfg):
            rec["credits"].update(_credits_phase(d, sid, nxt, mode, allow_live, only=pending))
        pending = {name for name in pending if not rec["credits"][name].get("ok")}
        if not pending or attempt == LOOKUP_ATTEMPTS or d.clock() + LOOKUP_RETRY_DELAY >= nxt:
            break
        sleep(LOOKUP_RETRY_DELAY.total_seconds())
    rec["result"] = "failed" if pending else "success"
    d.store.finish_slot(sid, "catch-up", "failed" if pending else "done")
    write_jsonl(cfg.logs_dir, rec)
    log.log(logging.WARNING if pending else logging.INFO, "時段 %s 補查 Reset 券 → %s", sid, rec["result"])
    return rec


def _credits_phase(d: Deps, sid: str, nxt: datetime, mode: str, allow_live: bool,
                   only: set[str] | None = None) -> dict:
    cfg, out = d.cfg, {}
    live = mode == "production" and allow_live and cfg.redemption_enabled
    for provider, make_provider in d.credit_providers():
        if only is not None and provider not in only:
            continue
        try:
            prov = make_provider()
            snap = prov.fetch_credits()
            account_ok = _account_ok(d.store, snap)
            plans = _plan_resets(d, provider, snap, nxt) if live and account_ok else {}
            client = _redemption_client(d, provider, prov, live)
            try:
                rep = run_redemption(provider, prov.fetch_credits, client, d.store, d.clock, sid, nxt,
                                     account_ok=account_ok, initial_snapshot=snap)
                out[provider] = _report_rec(rep, cfg)
                _save_snap(d.store, rep.snapshot)
            finally:
                for timer, credit_ids in plans.items():
                    remaining = [credit_id for credit_id in credit_ids if not d.store.credit_done(provider, credit_id)]
                    if remaining:
                        _register_reset(d, timer, remaining, sid)
        except Exception as exc:  # noqa: BLE001
            out[provider] = {"provider_name": provider.capitalize(), "error": f"{type(exc).__name__}: {exc}"}
            log.error("[%s] 券階段例外: %s", provider.capitalize(), exc)
    return out


def run_reset_once(d: Deps, timer: ResetTimer) -> dict:
    cfg = d.cfg
    if timer.provider not in cfg.enabled_providers:
        return {"result": "skipped", "reason": "模型觸發已停用"}
    unit = timer.unit_name(cfg.root)
    now = d.clock()
    rec = {
        "event": "reset_once", "unit": unit, "provider": timer.provider,
        "provider_name": timer.provider.capitalize(),
        "started_at": now.astimezone(cfg.tz).isoformat(),
        "scheduled_at": timer.scheduled_at.astimezone(cfg.tz).isoformat(),
        "expires_at": timer.expires_at.astimezone(cfg.tz).isoformat(),
        "next_trigger": _fmt(timer.next_trigger, cfg),
    }
    write_jsonl(cfg.logs_dir, {**rec, "result": "started"})
    try:
        if not cfg.redemption_enabled:
            rec.update(result="skipped", reason="自動兌換已停用")
        elif timer.expires_at > timer.next_trigger:
            rec.update(result="skipped", reason="券到期時間超過原定的下一班固定排程")
        else:
            wait_seconds = (timer.scheduled_at - now).total_seconds()
            if 0 < wait_seconds <= 60:
                rec["waited_seconds"] = wait_seconds
                sleep(wait_seconds)
            with _reset_lock(cfg):
                _redeem_scheduled_reset(d, timer, unit, rec)
    except Exception as exc:  # noqa: BLE001
        rec.update(result="failed", reason=f"{type(exc).__name__}: {exc}")
    d.store.delete_reset_timer(unit)
    rec["finished_at"] = d.clock().astimezone(cfg.tz).isoformat()
    write_jsonl(cfg.logs_dir, rec)
    logger = log.warning if rec["result"] == "failed" else log.info
    logger("[%s] 一次性 Reset %s → %s %s", timer.provider.capitalize(), unit, rec["result"], rec.get("reason", ""))
    return rec


def _redeem_scheduled_reset(d: Deps, timer: ResetTimer, unit: str, rec: dict) -> None:
    now = d.clock()
    if now < timer.scheduled_at:
        rec.update(result="skipped", reason="仍早於到期前 5 分鐘")
        return
    if now >= timer.expires_at:
        rec.update(result="skipped", reason="券已到期")
        return
    cfg = d.cfg
    nxt = min(timer.next_trigger, next_trigger(now, cfg.triggers, cfg.tz))
    rec["effective_next_trigger"] = _fmt(nxt, cfg)
    if timer.expires_at > nxt:
        rec.update(result="skipped", reason="券到期時間超過目前的下一班固定排程")
        return
    if not d.store.claim_slot(unit, "reset-once", now):
        rec.update(result="skipped", reason="此一次性排程已執行過")
        return
    provider = timer.provider
    try:
        for attempt in range(1, LOOKUP_ATTEMPTS + 1):
            if provider == "claude":
                refreshed = _refresh_claude_token(d, unit, "reset-once")
                if refreshed:
                    rec["token_refresh"] = _cli_rec(refreshed[0], cfg)
            prov = d.codex_prov() if provider == "codex" else d.claude_prov()
            snap = prov.fetch_credits()
            rec["lookup_attempts"] = attempt
            if snap.ok or attempt == LOOKUP_ATTEMPTS or d.clock() + LOOKUP_RETRY_DELAY >= timer.expires_at:
                break
            sleep(LOOKUP_RETRY_DELAY.total_seconds())
        client = _redemption_client(d, provider, prov, live=True)
        rep = run_redemption(provider, prov.fetch_credits, client, d.store, d.clock, unit, nxt,
                             account_ok=_account_ok(d.store, snap), initial_snapshot=snap,
                             target_expiry=timer.expires_at)
        rec["credits"] = _report_rec(rep, cfg)
        if not snap.ok:
            rec.update(result="failed", reason=rep.note)
        elif rep.attempts:
            rec["result"] = "attempted"
        else:
            rec.update(result="skipped", reason=rep.note)
        _save_snap(d.store, rep.snapshot)
    except BaseException:
        d.store.finish_slot(unit, "reset-once", "crashed")
        raise
    d.store.finish_slot(unit, "reset-once", rec["result"])


def _save_snap(store: StateStore, s: CreditsSnapshot) -> None:
    store.save_snapshot(s.provider, s.ok, s.available_count, s.nearest_expiry(), s.error)


def _report_rec(rep: RedemptionReport, cfg: Config) -> dict:
    s = rep.snapshot
    return {"provider_name": rep.provider.capitalize(), "ok": s.ok, "error": s.error,
            "available_count": s.available_count,
            "nearest_expiry": _fmt(s.nearest_expiry(), cfg),
            "needs_redeem_now": any(x.redeem for x in rep.decisions),
            "decisions": [{"credit": x.credit_id[-6:], "redeem": x.redeem, "reason": x.reason,
                           "expires_at": _fmt(x.expires_at, cfg), "schedule_at": _fmt(x.schedule_at, cfg)}
                          for x in rep.decisions],
            "attempts": [{**a, "expires_at": _fmt(a["expires_at"], cfg)} for a in rep.attempts],
            "note": rep.note}


def run_test_hi(d: Deps) -> list[CliResult]:
    """手動 hi 測試：呼叫已啟用的 CLI，不執行兌換。"""
    return _trigger_clis(d, None, "test-hi")
