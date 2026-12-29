# Validation Record: Track A 感測器與氣象署測站的差異

- **Environment**: Python 3.12.13、numpy 2.5.5、macOS arm64；`OPENBLAS_NUM_THREADS=OMP_NUM_THREADS=MKL_NUM_THREADS=NUMEXPR_NUM_THREADS=1`。
- **合成測試**（不連資料庫、不連網路、不讀 `IOT/`）：

  ```bash
  PYTHONPATH=track-b python -W error -m unittest discover -s track-b/sensor_station_agreement -t track-b -p 'test_*.py' -v
  ```

  結果：**65 個測試通過**（`-W error`）。`ruff check` 通過；`tools/ci/check_paths.py --all`、`tools/ci/check_links.py` 通過。

- **覆蓋範圍**：
  - **時間對位**：CODiS 的 `23:59:00` 記為隔日 00:00；00:00 的時間戳屬於剛結束的報表日、時段歸夜間；168 格連續逐時；感測器 primary 視窗需兩桶與最少樣本，S1 容許缺三桶不容許缺四桶，樣本以 `value_n` 加權。
  - **缺值與輸入驗證**：品質旗標與 `null` 視為缺值而不是零；回應碼、時區、站號、格數、重複時間戳、少一天資料都使失敗而不是修補；感測器快照拒收未知指標、未對齊的桶、重複桶。
  - **數值**：偏差、MAE、RMSE（與偏差、`n − 1` 標準差的關係，見下方「與 PROTOCOL 文字的差異」）、一致界線、Spearman 同分平均、Magnus 露點（20 °C／50% 為 9.26 °C、飽和時等於氣溫）、日區塊 bootstrap 的充分統計量與直接重抽結果一致、不足 3 天不給區間、時段邊界跨午夜、站間離散。
  - **端到端**：植入 +1.5 °C 偏差與 0.9 倍溼度，找回偏差、MAE、r 與區間；植入「同水氣、加熱 3 °C」時溫度偏差 3、溼度偏差為負、露點偏差約 0；過密小時只在 S2 被剔除；站台溫度有效不到 80% 時該站不入參考集、主要站失敗使整個 run `withheld` 且不可釋出；結果可重現、不受測站日順序影響。
  - **隱私與 run 生命週期**：run id 不得重用或含路徑；輸入檔事後被改動、或輸入 run 種類不對時 `analyze` 拒絕且不建立 run；感測器快照的裝置、指標或時間窗與 protocol 不符（時間窗沒有涵蓋評估窗與前後各一小時）時整個 run `failed`（不是把格子隱匿），涵蓋更寬的快照則接受；失敗（含中斷）只留例外型別；CODiS 回應格式不符時 `fetch-station` 失敗且不存檔；`publish` 拒絕被改過的摘要、含時間戳、大整數、多餘欄位或長陣列的摘要，重新檢查每一道揭露門檻（配對數、時段、區間天數、日內振幅天數、站間離散），且不會只寫出一半（`summary.json` 與 `REPORT.md` 任一已存在就都不寫）；私有檔權限 `0600`、目錄 `0700`。

## 授權環境執行紀錄（本機）

以 commit `758b8841e5`（`package_dirty = false`）執行，`PROTOCOL.md` SHA-256 為 `2eaee377805c69b3f6b439f02e03e25ea21dbc4859ee7dfc959d37a603441f2c`；每個 run 各執行一次。

| run | 內容 | 狀態 |
|---|---|---|
| `station-001` | CODiS 五站 × 7 報表日，35 個回應 | `complete` |
| `sensor-001` | `insight_pi_5m` 兩台裝置、`temp_c` 與 `rh_pct`，7,954 列（唯讀角色，經 SSM port-forward） | `complete` |
| `analysis-001` | 36 個輸入檔的 SHA-256 皆記於 `run.json`；主要格 6 / 6 通過門檻；108 格都沒有被隱匿 | `complete` |

`analysis-002` 在審查後的程式（見下節）上對同一組輸入重跑一次，`analysis.json` 與 `public_summary.json` 的 SHA-256 與 `analysis-001` 完全相同，所以以下修訂沒有改變任何數字。

`analysis-003` 以 commit `644f08baa5`（`package_dirty = false`）、protocol v1.1，在同一份 `sensor-001` 與 `station-001` 快照上執行一次：`status = complete`，主要格 6 / 6。`analysis.json`（逐小時配對）的 SHA-256 與 `analysis-001` 相同（`c9dc1460…e119d`）；`public_summary.json` 與 `analysis-001` 的差別只有 `protocol_version`（1.1）與每個溫度 primary 格少了 `lag` 欄位，其餘逐欄相同。[reports/summary.json](reports/summary.json) 與 [reports/REPORT.md](reports/REPORT.md) 的表格由 `analysis-003` 產生。

`analysis.json`（逐小時配對）與全部原始快照留在 `.private/runs/`；`public_summary.json` 經審閱後以 `publish` 複製為 [reports/summary.json](reports/summary.json) 並產生 [reports/REPORT.md](reports/REPORT.md)，其中「觀察」一節為人工依表撰寫，推論已標 `[INFERENCE]`。

凍結前只看過感測器的樣本數與時間範圍、CODiS 單日回應格式；沒有看過任何感測器與測站的比較，見 PROTOCOL 狀態列。

## 執行後的獨立審查與修訂

執行後由獨立的 reviewer 與 security-reviewer 各審一次，沒有 CRITICAL 或 HIGH；已修正的項目（`analysis-001` 的數字不受影響，因其五站都通過品質門檻、輸入也符合 protocol）：

- 站間離散改為依 PROTOCOL 4.9 對**全部**五站計算並固定「至少 4 站有值」（原本只用通過品質門檻的站，且門檻在站少時降為 3）。
- 感測器快照的裝置、指標、時間窗與 protocol 不符，或帶有未要求的裝置，改為 `failed`；`fetch-sensor` 不再接受 `--devices`。
- 釋出檢查改為欄位白名單加每道門檻的重新檢查；`_guarded` 先記錄原始例外再寫終態，中斷也留下 `failed`；輸入 run 的種類先於建立 run 目錄檢查；`run.json` 另記共用的 `runtime.py` SHA-256。
- CODiS：拒絕重新導向、回應上限 1 MiB、時間戳帶非 +08:00 偏移時拒絕、格式不符不存檔。資料庫：非 loopback 主機要求 TLS，密碼讀入後即自環境移除，不傳給 `git` 子程序。
- 補測試：S2 的過密規則看一小時視窗而非兩桶視窗、剛好過門檻的測站保留、S1 的樣本數門檻、午夜時間戳落在夜間時段、相關係數區間的無法估計規則。

## PROTOCOL v1.1 修訂（事後）

看過 v1.0 結果之後刪除 4.8「時間延遲」：`L = −6…+6` 小時的掃描沒有物理依據（兩邊同為 UTC+8、感測器時鐘已同步，對位誤差至多約 1 分鐘，且已在 primary 視窗 `t ± 5 分` 內；逐小時配對也解析不了）。v1.0 報告把 `uno-002` 落在邊界的最佳延遲寫成「讀值比戶外晚數小時」，那是錯誤解讀，已在報告的「觀察」更正。刪除只動這一項描述性分析：`analysis.json` 逐位相同，`public_summary.json` 除 `lag` 外逐欄相同。連帶的程式改動：感測器取數的前後餘裕由 7 小時縮為 1 小時（S1 只需 30 分鐘），快照檢查改為「涵蓋」而非「相等」，所以既有的 `sensor-001` 不必重取。

## 與 PROTOCOL 文字的差異（說明，不改變計算）

- `sd_diff` 與一致界線用 `n − 1` 的標準差，所以 `RMSE² = 偏差² + 標準差² × (n − 1) / n`；PROTOCOL 4.3 的簡寫略去最後一項。
- 每格 bootstrap 的亂數種子為 `[20261221, crc32("裝置|參考站|變數|視窗")]`，同一格重跑得同一區間；PROTOCOL 只固定 20261221。
- 輸入檔的 SHA-256 記在 `analyze` 的 `run.json`（啟動前），輸出的 SHA-256 記在 `manifest.json`；PROTOCOL 7 把兩者都寫成 manifest。

## 限制

- 測試證明程式依 PROTOCOL 運算，不證明真實資料的品質：感測器位置沒有紀錄，差異無法分成感測器誤差與擺放、距離的影響。
- 評估窗只有 7 個報表日（`uno-002` 約 6 天、146 小時）；日區塊 bootstrap 區間粗略。
- 感測器資料取自 `insight_pi_5m`，只含 Pi 時鐘已同步且品質有效的樣本；補送較晚才進桶的樣本可能沒有計入。
- CODiS 近期資料可能仍是初步值，之後可能被修訂；快照以 `sha256` 固定了這次的內容。
