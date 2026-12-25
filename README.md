# AI Quota Keeper

在固定時間（預設台灣時間 **07:00 / 12:05 / 17:10 / 22:15**）各對 Codex CLI 與 Claude Code CLI 送出一次 `hi`，
讓 5 小時額度視窗按固定節奏開始計時。Codex 和 Claude 的 Reset 券在到期前 5 分鐘自動嘗試兌換。需要在兩班之間兌換時，會加開只處理 Reset 的 systemd 使用者排程。見 [Reset 券政策](docs/RESET_POLICY.md)。

## 需求
- Linux / WSL2（systemd user timer）、Python 3.11+
- 已登入的 `codex` 與／或 `claude` CLI
- Codex 和 Claude 優先用 `~/.local/bin/` 的安裝入口。觸發時若找不到或無法啟動，會改試 nvm 裡的 CLI。Codex 也可透過系統 `PATH` 執行。

## 安裝
```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cp config.example.toml config.toml   # 視需要修改
./scripts/install.sh                 # 安裝 systemd user timer
```
WSL2 若會被閒置回收，可另設 Windows 排程備援，見 [docs/WINDOWS_SCHEDULER_TASK.md](docs/WINDOWS_SCHEDULER_TASK.md)。

更新既有安裝時，請將本機 `config.toml` 的 `triggers` 改成 `["07:00", "12:05", "17:10", "22:15"]`，
再執行 `./scripts/install.sh` 重新載入計時器。

## 選擇啟用的模型

Codex 和 Claude 預設都啟用。若要只啟用 Claude，在本機 `config.toml` 的既有區段中設定：

```toml
[codex]
enabled = false

[claude]
enabled = true
```

模型開關同時控制 CLI 觸發、查券和自動兌換（含已建立的一次性 Reset）。
排程啟動時讀取設定。可用 `./ai-quota-keeper status --cached` 確認啟用狀態。
新觸發與兌換紀錄只會包含已啟用的模型，並標示 `Codex` 或 `Claude`。

## 指令
```bash
./ai-quota-keeper status [--json] [--cached]
./ai-quota-keeper health | history | credits | logs [--errors]
./ai-quota-keeper logs --resets                                # 查看一次性排程及兌換紀錄
./ai-quota-keeper dry-run [--now 2026-11-30T17:10:00+08:00]   # 模擬 Reset 判斷，不兌換
./ai-quota-keeper test-hi                                     # 真實送出 hi，不兌換
./scripts/status.sh | uninstall.sh
.venv/bin/pytest -v
```
`run-scheduled`、`run-reset-once` 和 `run-startup` 僅供排程器或開機服務呼叫，執行時可能真實兌換 Reset 券。

## 文件
- [架構](docs/ARCHITECTURE.md)
- [Reset 券政策](docs/RESET_POLICY.md)
- [測試](docs/TEST_REPORT.md)
- [Windows 排程備援](docs/WINDOWS_SCHEDULER_TASK.md)

## 注意
Claude 券的查詢與兌換使用非公開的 OAuth 介面（與 Claude Code CLI 相同），可能隨時變動。Token 只在記憶體中讀取，不寫入、不刷新、不記錄。

## 授權
MIT
