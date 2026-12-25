# Reset 券政策

## 兩種「重置」不可混淆
- **Usage window reset**：5 小時 / 每週額度視窗的正常重置（`resetsAt`），無法也不需要兌換。
- **Redeemable reset credit**：平台授予、可主動兌換、帶到期時間的免費 Reset 券。本系統只處理這一種。

## 兌換規則（`redemption/policy.py`）
固定排程先檢查可用、未暫停、已生效且種類正確的券，再送出兩個 CLI 的 `hi`，避免等 `hi` 完成後才處理即將到期的券。例外：Claude 登入憑證已過期（或 1 分鐘內到期）時查券必定失敗，因此先送 Claude 的 `hi` 讓 CLI 更新憑證再查券，該班不再重複送。以查券後的時間 `now` 判斷，並保留下一班固定排程的表定時間 `next_trigger` 作為上限。
- `now < expires_at <= next_trigger` 且剩餘時間不超過 5 分鐘，這一班直接嘗試兌換。剛好剩 5 分鐘也符合。
- 同樣會在下一班前或剛好在該班到期，但還剩超過 5 分鐘時，為該平台與到期時間建立 systemd 使用者一次性排程，執行時間為 `expires_at - 5 分鐘`。同一平台、相同到期時間的券共用一個排程。
- 到期晚於下一班固定排程的券留到之後判斷。
- 一次性排程只處理 Reset，通常不會送出 `hi`。唯一例外是 Claude 憑證已過期時，先送一次 Claude `hi` 讓 CLI 更新憑證（紀錄於 `token_refresh`），再查券和兌換。若當時 5 小時視窗已結束，這次 `hi` 會開始新的視窗。若提早醒來，最多等待 60 秒到原定時間後再查券。等待後仍早於原定時間或時間差超過 60 秒時，記錄跳過。一次性任務不會再建立排程。執行時重新查詢，僅嘗試兌換該平台、該到期時間且仍符合上述條件的券。原本的券若已手動用掉或已過期，會留下跳過紀錄。
- 無到期時間、僅有總數無明細、讀取失敗、種類不符、帳號與綁定不符 → 保守不兌換並記錄原因。
- 多張券依 `expires_at` 由早到晚（同時到期以 id 排序）；每次嘗試後重新查詢；僅在 `reset` 成功且仍有已使用額度時才考慮下一張。
- `ai-quota-keeper logs --resets` 可查排程建立結果、預定與實際執行時間、判斷及兌換結果。
- 一次性排程由目前的 systemd 使用者管理員保管，重啟管理員或 WSL 後會消失，因此同時記錄在 SQLite（`reset_timers`）。開機服務 `ai-quota-keeper-restore.service` 執行 `run-startup`，先重建尚未執行的排程（等同 `restore-resets`）；已過預定時間但券未到期時立即執行。恢復本身不查券、不兌換。重啟時券已到期則記錄跳過。
- 一次性排程查券失敗時（例如剛開機網路未就緒），每 15 秒重試，最多共 3 次，且不超過券的到期時間。
- 固定班次錯過時（WSL 未執行、電腦睡眠或執行中斷），`hi` 不補跑，但會在 WSL 啟動或 timer 遲到觸發時補查一次券，依相同規則立即兌換或補排一次性排程。
  - 在班次的 120 秒容許時間內啟動時，先等時間結束，讓固定排程優先執行。該班已完成則不補查。
  - 查券失敗時每 15 秒重試，最多共 3 次。仍失敗則記錄 `failed`，下次啟動可再補查。
  - Claude 憑證已過期時，只有最近紀錄顯示可能有券在下一班前到期（或無法判斷）才送 `hi` 更新憑證，避免不必要地開始新的 5 小時視窗。
- 限制：券到期前 WSL 都沒有執行時無法兌換，本系統不會主動喚起 WSL。

## 冪等與不確定結果
- 每次兌換先寫入 SQLite（`redemptions`，state=pending）再呼叫 consume。
- `reset` / `alreadyRedeemed` → state=done，該券永不再送。
- `nothingToReset` / `noCredit` → 平台確定未消耗；之後的排程可用新 UUID 重試。
- `timeout` / `authError` / `unexpected` → 結果不確定，保持 pending；下次**重用同一把 idempotency key**。

## 防止誤兌換（多層）
1. 只有 `run-scheduled`（固定排程）、`run-reset-once`（一次性排程）和 `run-startup`（開機服務）會建立可真實兌換的 client。
2. `status / credits / dry-run / test-hi / history / logs / health / restore-resets / install` 不建立任何可兌換 client。
3. `LiveRedemptionClient` 在 pytest 執行中或設定 `AI_QUOTA_KEEPER_FORBID_CONSUME` 時一律拒絕。
4. 測試 fixture 會封鎖真實 `codex app-server` 啟動。

## Claude
券的查詢與兌換都沿用 Claude Code CLI 自己的呼叫（非公開介面，只送往 api.anthropic.com，不刷新、不記錄 token）：
- 查詢：`GET /api/oauth/usage?cedar_ember=1`，讀取 `cedar_ember.grants`（id、`resets_left`、`ends_at`、`paused`）。
- 兌換：`POST /api/organizations/{organizationUuid}/reset_rate_limits`，body `{"program":"cedar_ember","grant_id":<券 id>,"request_id":<idempotency key>}`。
  回應 `result`：`reset` / `already_used` 視為已消耗；`not_limited` / `ineligible` / `cooldown` 視為未消耗，之後可用新 key 重試；
  逾時、HTTP 錯誤、未知結果視為不確定，下次重用同一把 key。
- 判斷規則和可執行兌換的入口與 Codex 相同。Codex 券種類為 `codexRateLimits`，Claude 券種類為 `claudeLimitReset`。
- 此為非公開介面，Claude Code 改版後可能失效；失效時會記錄錯誤、不會重複亂送。
