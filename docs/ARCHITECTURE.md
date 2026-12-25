# 架構

```
systemd timer (07:00/12:05/17:10/22:15 Asia/Taipei) ─┐
Windows Task Scheduler（選用備援）─────────────┴─> ai-quota-keeper run-scheduled
                                                      │
   orchestrator.run_scheduled
   ├─ current_slot()           容許 120s，超過 → missed（不補跑 hi，只補查券）
   ├─ global_lock (flock) + StateStore.claim_slot（時段去重、異常結束可接手）
   ├─ Claude 憑證已過期 → 先執行 claude.run_hi 由 CLI 更新（一次性 Reset 亦同）
   ├─ credits phase（共用 Reset 鎖）
   │   ├─ Codex: AppServer(account/rateLimits/read) → policy.evaluate → redemption.service → client
   │   ├─ Claude: ClaudeResetProvider → policy.evaluate → redemption.service → ClaudeRedemptionClient
   │   └─ 尚未進入到期前 5 分鐘的券 → systemd 使用者一次性 timer
   │       └─ run-reset-once → 重新查券與判斷時間 → redemption.service（只處理 Reset）
   │       └─ WSL 重啟後：ai-quota-keeper-restore.service → run-startup → 依 SQLite 重建 timer，並補查錯過班次的券
   ├─ codex.run_hi  ─┐ 互相獨立；各自逾時 60s、獨立空白工作目錄、process group 終止
   └─ claude.run_hi ─┘
```
| 模組 | 職責 |
|---|---|
| scheduler.py | 純函式排程計算，可注入 Clock |
| reset_timer.py | 建立 systemd 使用者一次性 Reset 計時器 |
| runner.py | 無 shell 的子行程、逾時終止、錯誤分類、CLI 路徑解析 |
| providers/ | codex / claude 的 hi 指令與券查詢 |
| appserver.py | JSON-RPC stdio 客戶端（握手、id 配對、逾時、生命週期） |
| redemption/ | policy（決策）、service（流程+持久化）、client（Live/DryRun/Unsupported）、mock |
| state_store.py | SQLite：slot_runs、runs、redemptions、reset_timers、snapshots、meta |
| logging_setup.py | 輪替日誌 + trigger.jsonl + token 遮罩 |
| status.py / cli.py | 狀態彙整與管理指令 |

資料：`data/state.db`（0600）、`logs/application.log|error.log|trigger.jsonl`（輪替）。
Codex 實際使用 CLI 既有登入；Claude 券查詢與兌換只在記憶體讀取 access token（不寫入、不自行刷新、不離開 api.anthropic.com）；過期時由 Claude CLI 更新。
