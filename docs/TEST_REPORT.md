# 測試

執行：`.venv/bin/pytest -v`

涵蓋範圍：
- 排程計算（跨日/月/年、UTC 轉換、邊界、missed 不補跑）
- Reset 判斷（到期、生效、已使用、無到期、多張券、同時到期、明細為 null、僅有總數、不同類型、帳號不符）
- 一次性 Reset 排程（到期前 5 分鐘、跨日、同平台同到期時間共用計時器、建立成功及失敗紀錄）
- 一次性 Reset 執行（提早醒來只等待一次、準時、延遲但仍有效、剛好已過期、重新查詢後跳過已手動兌換的券、保留其他到期時間的券、當班排程設定變更、憑證有效時不送出 `hi`）
- Claude 憑證過期時先由 CLI 更新再查券與兌換（固定與一次性排程、更新失敗時不兌換、同一班不重複送 `hi`）
- 重啟後恢復一次性 Reset 排程（遺失後重建、逾時立即執行、執行中斷後重跑、已到期、已停用、不重複兌換）與查券重試
- 錯過固定班次後補查券（開機、timer 遲到、容許時間內讓固定排程優先、執行中斷、網路重試、憑證過期、不重複補查）
- 兌換流程（以 Mock 驗證 reset / alreadyRedeemed / nothingToReset / noCredit / timeout 重用 key / 重複排程不重複兌換 / 平台拒絕）
- Live client 的規格 payload（fake transport）
- CLI 觸發（成功、互不影響、不存在、認證失敗、模型不支援、逾時、非零 exit、effort 降級、不同 HOME/PATH、process group 終止）
- 時段去重、全域鎖、異常結束復原
- 安全：dry-run / status / credits / test-hi 不會 consume、Live client 在測試中被拒、token 遮罩、安裝腳本不含兌換

測試使用模擬 client 或 transport，並封鎖真實 Reset 兌換及 systemd 排程建立。
