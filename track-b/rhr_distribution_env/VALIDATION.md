# Validation record

## 合成測試（不讀 `IOT/`）

```bash
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 PYTHONPATH=track-b \
  python -m unittest discover -s track-b/rhr_distribution_env -t track-b -p 'test_*.py' -v
```

結果：本機（Python 3.12、LightGBM 4.7、scikit-learn 1.10）**59 個合成測試全數通過**（約 2 分鐘）。LightGBM 與 scikit-learn 為必要套件，不需要 `torch` 或 `shap`。

覆蓋範圍：

- **特徵階梯**：各階梯加上 protocol 指定的族且沒有重複欄位；A0 與 Wave 12 主要特徵集、B0 與 Wave 12 F4 逐欄相同；oracle 欄位只在 A5；缺族、族為空、環境族欄位重疊、oracle 外洩都被拒絕。真實面板程式（`rhr_inputs_v2`，合成輸入）提供所有族，前綴與 protocol 相同。
- **擬合器**：預設種子與網格的 D1、欄位相同的 D4 與 Wave 12 的 `forms.fit_d1`、`forms.fit_d4` 輸出逐位相同；不同種子在特徵抽樣下產生不同且可重現的擬合；固定超參數照用、只由 validation 選樹數；D4 的位置欄位與尺度欄位各自進入對應的模型（只在尺度欄位的訊號由尺度模型取得、不在兩組欄位中的欄位被忽略）。
- **gate**：計數、環境缺值率與整欄缺值數；某族在某切分全缺值即停止；鍵（逐列）、觀察類別、各切分列數與人數、保留閾值與 Wave 12 不一致皆停止；面板重構檢查失敗停止；報告不含參與者 ID。
- **Wave 12 重現關卡**：基底 D1、D4 的 `μ(S+G), σ(S+G)` 變體與 F4 的 D1 的 validation RPS 與 Wave 12 差 > 1e-9、基底未擬合成功、閾值集合不同皆停止；完整管線以由 Wave 12 程式產生的參考 run 驗證通過。
- **洩漏**：改動 test 列（標籤、環境與 oracle 欄位）不改變任何選到的超參數與 validation 分數；改動 oracle 欄位不改變任何非 oracle 模型。
- **端到端**：在植入位置效應（真實環境）與 oracle 效應的世界中，主要檢定找到 ΔRPS 增益，且優於三個安慰劑，判讀為「有增益」，1% 的效應大小判準不成立；oracle 的增益大於真實環境；D4 拆解指出增益在位置模型；逐閾值 Brier 的平均等於 ΔRPS；種子底線、季節分層與 D0／D1 事件層級比較都有輸出；`distributions.npz` 為合法分布且與 test 鍵一致。
- **虛無世界與規則**：環境為純雜訊時不判為有增益；判讀規則各分支（有增益且優於安慰劑、不優於安慰劑、較差、未偵測到、安慰劑缺失）與 1% 判準、最小可偵測效應（雜訊大、樣本小時不能排除增益）、種子範圍標註。
- **生命週期**：`tune`／`evaluate` 在 protocol 未凍結時拒絕、run 目錄 exclusive 不覆寫、缺少參考時拒絕、失敗只留例外型別、輸出權限 0600 且在私有目錄內、`evaluate` 在重擬合無法重現 `tune` 時拒絕。

## 授權環境執行紀錄（Terra）

- `gate-002`：`complete`；只含計數、環境缺值率與核對（test 的鍵與類別、各切分列數與人數、保留閾值皆與 Wave 12 一致），未擬合任何模型，凍結前唯一執行的指令。結果記於 [PROTOCOL.md](PROTOCOL.md) §11。
- 凍結後（protocol SHA-256 記於各 run 的 `run.json`），`tune-001`（`complete`，只載入 train 與 validation；基底 A0 的 D1、D4 的 `μ(S+G), σ(S+G)` 變體與 B0 的 D1 的 validation RPS 與 Wave 12 的 `tune-001`、`tune-f4-001` 逐位相同，重現關卡通過）→ `eval-001`（`complete`，重新擬合並核對與 `tune-001` 的每個模型一致後才計分 test）。各執行一次，種子 20261223；沒有因結果重跑、換種子或調整網格；沒有失敗或隱匿的模型，主要檢定族為 3 個（K = 3, 5 的 test onset 數皆 ≥ 30）。
- 結果（`tune.json`、`evaluation.json`、`distributions.npz`）留在 Terra 的 `rhr_distribution_env/.private/runs/`，未經揭露審查不得移入追蹤目錄。
- 同一組 59 個合成測試在凍結前於 Terra（Python 3.13、LightGBM 4.7）通過。Terra 的 Git checkout 是舊結構；本模組以整個目錄複製到 `rhr_distribution_env/`（沒有修改既有檔案），Wave 12 與其他匯入模組的程式與本倉庫逐檔 SHA-256 相同（Terra 另有 `rhr_distribution/export.py`，本波不匯入）。

## 限制

- 合成測試使用縮小的網格與重抽數；凍結值只在真實執行使用。
- 合成世界的環境效應是植入的，不能推論真實資料。
- 合成測試不涵蓋 Terra 的計算量與完整超參數網格（D1 與 D4 各特徵集分別調參，擬合數量較 Wave 12 的單一特徵集多）。
