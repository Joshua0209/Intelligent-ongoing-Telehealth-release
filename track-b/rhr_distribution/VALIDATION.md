# Validation record

## 合成測試（不讀 `IOT/`）

```bash
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 PYTHONPATH=track-b \
  python -m unittest discover -s track-b/rhr_distribution -t track-b -p 'test_*.py' -v
```

環境：Python 3.12、pandas 3.1.2、numpy 2.5.5、scikit-learn 1.10.0、scipy 1.18.1、LightGBM 4.7.0。Terra 的環境為 Python 3.13.11、pandas 3.0.3、numpy 2.4.3、scikit-learn 1.8.0、scipy 1.17.1、LightGBM 4.7.0（與 Wave 8 的 run 相同；LightGBM 裝在獨立的 `~/.venvs/tb-iot`，以 `--system-site-packages` 沿用其餘套件）；同一組合成測試在 Terra 上通過。

覆蓋範圍：

- **類別與離散化**：`floor(Δ) = RHR − ⌈b⌉`（整數與半整數 `b_t`）、兩端截尾、`P(Δ ≥ K)` 等於類別加總（`K = 10` 因不是 bin 邊界而被拒絕）、連續 CDF 離散化後與模擬的整數 RHR 類別頻率一致（兩種 `c_t`）、機率檢查與共用下限。
- **計分與校準**：完美預測的 RPS 為 0、RPS 有界；下限使 log score 有限且對所有模型相同；在已知世界中真分布在 RPS、log score、pinball 上優於過度自信、對稱與全體分布；過度自信使 log score 的懲罰大於 RPS；PIT 在真分布下近似均勻、過窄時呈 U 形；依預測標準差分層的 80% coverage 在真分布下接近名義值；貢獻者不足的格被隱匿。
- **基準**：B1 只使用嚴格較早日期的標籤（含窗口截斷、他人標籤不入、改動一個標籤不影響較早的列）；shrinkage 為合法分布且無歷史時退回 B0；B2 恢復世界的迴歸係數並接近 oracle；非正的尺度被拒絕。
- **各形式**：D1、D2a、D2b、D3、D4 輸出合法分布且優於全體分布；D4 接近 oracle；D2a 的機率對閾值單調且不使用 validation 標籤；D3 的分位數 PCHIP CDF 與已知常態的誤差 < 0.03（近似）並能處理交叉或並列的分位數；D4 的折以 28 日區塊輪流分派且前後 14 日 purge，殘差形狀使用樣本外殘差；尺度倍率由 validation RPS 選。
- **統計**：成對區塊 bootstrap 偵測真實差距、虛無差異不顯著；Holm 調整。
- **切分與面板**：新切分的日期範圍；事件閾值皆為 bin 邊界；真實面板程式（`rhr_inputs_v2`）在自訂切分下個人 Garmin 尺度與 `heat_z` 只由新 train 決定、預設切分逐列重現 Wave 5 面板；主要特徵集不含環境與 oracle 欄位。
- **歸因與圖表**：精確的組別 Shapley 值對可加函數等於解析解、交互作用對稱分配、忽略的欄位為 0、效率性（因子貢獻加上背景平均等於預測）；因子群必須恰好劃分模型欄位；受試者、日子的選擇規則不看結果；圖檔可產生，refit 與 `tune` 不一致時拒絕。
- **流程**：`gate` 只含計數、面板重構檢查失敗與 RHR 不在整數格點時停止、不輸出識別碼、小切分隱匿；`tune` 不使用 test（改動 test 標籤不改變任何選擇）、`D_best` 由 validation RPS 決定；`tune`／`evaluate` 在 protocol 未凍結時拒絕；`evaluate` 在擬合無法重現 `tune` 或特徵集不同時拒絕；run 目錄 exclusive、不覆寫、權限 0600、失敗只記例外型別；報告只含聚合統計；`distributions.npz` 含合法的逐列機率。
- **模型檔匯出（`test_export.py`）**：以合成世界（21 個 `sg-v1` 特徵，`g_*` 含缺值）擬合的小型 D1；樹的壓縮編碼（內部節點與葉的索引、葉索引 `−1 − 值`、單葉樹、`x ≤ 門檻` 往左）；LightGBM 缺值型為 `None` 的節點預先算出缺值方向（`0.0 ≤ 門檻`）、`Zero` 型缺值與類別型分裂被拒絕；只匯出 `best_iteration` 內的樹，且每類樹數相同；參考評估器（numpy）的 softmax 與 `booster.predict(num_iteration=best)` 在含 NaN、落在邊界與超出訓練範圍的隨機列上相差 ≤ 1e-9；群組互斥並恰好涵蓋 21 個特徵參考列至多 50 列、固定種子、缺值為 `null`、只含模型特徵；驗證拒絕不合格的檔案（群組重疊或缺漏、參考列多或少欄、類別數不是 20、特徵索引越界、某類缺樹、非有限數）；合成檔 0600、可重現、不覆寫；真實路徑的 run 生命週期（`run.json`／`manifest.json`、目錄與檔案 0600、不覆寫、protocol 未凍結則拒絕、重新擬合與 tune 記錄不一致則拒絕並記為 failed、只記例外型別）。

## 授權環境執行紀錄（Terra）

- `gate-001`：`complete`；只含計數、缺值率、面板重構檢查（預設切分逐列重現 Wave 5 面板）與整數格點檢查，凍結前唯一執行的指令。計數結果與保留的閾值集合記於 [PROTOCOL.md](PROTOCOL.md) §11。
- 凍結後，主要特徵集 `S + G`：`tune-001`（`complete`，只載入 train 與 validation）→ `eval-001`（`complete`，重新擬合並核對與 `tune-001` 一致後才計分 test）。各執行一次，種子 20261221；沒有因結果重跑、換種子或調整網格；沒有失敗或隱匿的模型。
- 描述性的 F4 敏感度特徵集（protocol §4.1）：`tune-f4-001`、`eval-f4-001`，皆 `complete`；使用同一份 `gate-001`，其結果為描述性，不改變主要檢定族與主要特徵集下鎖定的 `D_best`。
- 探索性圖表：`fig-001`（`complete`；`figures` 指令重新擬合 D1，核對超參數與樹數和 `tune-001` 一致後才作圖）。這是凍結後的描述性附錄，不屬於預先登記的分析，報告沒有用到；`figures` 指令與 `figures.py` 已移出本倉庫。圖含個人衍生資料，只在授權環境的 `.private/runs/fig-001/`，不得提交。
- 結果（`tune.json`、`evaluation.json`、`distributions.npz`）留在 Terra 的 `rhr_distribution/.private/runs/`，未經揭露審查不得移入追蹤目錄。Terra 的 Git checkout 是舊結構，`package_dirty=true`；程式與 protocol 的實際版本以各 run 的 `run.json` 的 `source_sha256` 與 `protocol_sha256` 為準。
- Terra 上為此執行修改了兩個既有檔案（它們現在合併在 `rhr_common/panels.py`，只新增有預設值的參數）；修改前的版本備份在 `~/iot-backup-20261221/`。LightGBM 裝在獨立的 `~/.venvs/tb-iot`，沒有改動共用環境。

## 既有程式的回歸檢查

面板切分參數化（現在在 `rhr_common/panels.py`，只新增有預設值的參數）後，當時既有模組的合成測試全部通過。那些模組已不在本倉庫；`common/` 與各實驗現有的合成測試見各自的 README。

## 限制

- 合成世界的真分布是位置—尺度加偏態，D4 在其中接近 oracle 是預期的；這不能推論真實資料。
- 合成測試不涵蓋 Terra 的計算量與完整超參數網格；`tune` 的耗時（尤其 D1、D3）需在授權環境觀察，不因耗時縮小凍結的網格。
- 真實資料的整數格點假設（`RHR_{t+1}` 為整數、`b_t` 為 0.5 的倍數）由 `gate` 檢查，不符則停止。
