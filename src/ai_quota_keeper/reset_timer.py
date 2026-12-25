"""建立只執行一次的 systemd 使用者 Reset 排程。"""
from __future__ import annotations

import hashlib
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .redemption.policy import reset_time


@dataclass(frozen=True)
class ResetTimer:
    provider: str
    expires_at: datetime
    next_trigger: datetime

    @property
    def scheduled_at(self) -> datetime:
        return reset_time(self.expires_at)

    def unit_name(self, root: Path) -> str:
        identity = (str(root.resolve()), self.provider, self.expires_at.astimezone(timezone.utc).isoformat(),
                    self.next_trigger.astimezone(timezone.utc).isoformat())
        key = hashlib.sha256("\0".join(identity).encode()).hexdigest()[:20]
        return f"ai-quota-keeper-reset-{key}"


def reset_active(unit: str) -> bool:
    """一次性排程仍在等待，或其工作正在執行。"""
    result = subprocess.run(["systemctl", "--user", "is-active", f"{unit}.timer", f"{unit}.service"],
                            capture_output=True, text=True, timeout=8, stdin=subprocess.DEVNULL)
    return any(state in ("active", "activating") for state in result.stdout.split())


def schedule_reset(timer: ResetTimer, root: Path, now: datetime, env: dict[str, str]) -> None:
    remaining = timer.scheduled_at - now
    if remaining <= timedelta(seconds=10):
        # 建立 transient unit 時，臨近的絕對時間可能已經過去。
        delay_us = max(1_000, remaining // timedelta(microseconds=1))
        when = f"--on-active={delay_us}us"
    else:
        when = f"--on-calendar={timer.scheduled_at:%Y-%m-%d %H:%M:%S.%f} UTC"
    cmd = ["systemd-run", "--user", "--collect", "--quiet", "--expand-environment=no",
           f"--unit={timer.unit_name(root)}", f"--working-directory={root}", when,
           "--timer-property=AccuracySec=1ms", "--timer-property=RemainAfterElapse=no",
           "--property=TimeoutStartSec=360s",
           "--service-type=oneshot", "--setenv=PYTHONUNBUFFERED=1"]
    for key in ("PATH", "CODEX_HOME", "AI_QUOTA_KEEPER_FORBID_CONSUME"):
        if key in env:
            cmd.append(f"--setenv={key}={env[key]}")
    cmd.extend([sys.executable, "-m", "ai_quota_keeper", "run-reset-once", timer.provider,
                timer.expires_at.isoformat(), timer.next_trigger.isoformat()])
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=8, stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"systemd-run exit {result.returncode}")
