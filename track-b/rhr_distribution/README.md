# Wave 12: 次日 RHR 偏離的分布預測（暫定編號）

預測 `Δ = RHR_{t+1} − 個人基準 b_t` 的整個條件分布（固定 1 bpm、對稱 20 類，`k = RHR_{t+1} − ⌈b_t⌉` 截尾在 −10 與 +9），與強基準（個人經驗分布、回歸到平均加經驗殘差）比較，並和直接預測事件機率（`P(Δ ≥ K)`，`K = 3, 5, 7`）逐列配對；同時檢查分布的校準與寬度。承接舊版 categorical GRU（Wave 0.5a）的分布式想法，修正其 300 類絕對 RHR、均勻 pseudocount 與弱基準等設定；差異見 [PROTOCOL.md](PROTOCOL.md) §0。

只做預測評估，不是因果推論或臨床預警。

**狀態：** [PROTOCOL.md](PROTOCOL.md) 已凍結 v1.0（2026-12-21）；凍結前只執行了僅含計數的 `gate-001`（見 PROTOCOL §11）。`tune`、`evaluate` 各執行一次；結果留在 `.private/runs/`，見 [VALIDATION.md](VALIDATION.md)。切分為 train 2020-05-28 至 2022-12-30、validation 2023-01-01 至 2023-06-29、test 2023-07-01 至 2024-09-16，**不是**未碰過的 holdout，鍵也不同於 Wave 5／6／8，不與其預測逐列比較。

## 檔案

- `bins.py`：類別（`floor(Δ)` 截尾）、連續 CDF 的離散化（`c_t = ⌈b_t⌉ − b_t`）、事件機率與機率檢查、計分用的共用機率下限。
- `scoring.py`：RPS、log score、pinball、隨機化 PIT、coverage、依預測標準差分層的條件校準。
- `baselines.py`：B0（全體分布）、B1（個人已知標籤的經驗分布向 B0 收縮；只用嚴格較早的標籤）。`locscale.py`：B2 與 D4 共用的位置—尺度加經驗殘差形狀。
- `forms.py`：D1 多類別、D2a／D2b 序數、D3 分位數、D4 位置—尺度（含樣本外殘差）；D0 直接二元重用 Wave 8 的 LightGBM。
- `evaluate.py`：逐列損失的 28 日區塊 bootstrap（成對）、Holm；事件 Brier／AUROC 重用 Wave 8 的 `boot`。
- `study.py`：`gate`、`tune`、`evaluate_run`；`run.py`：入口與 run 生命週期；`design.py`：凍結的設定。
- `export.py`：把 D1 匯出成雲端預測用的模型檔 `risk-model.v2`（格式見[分布預測的設計](../../docs/track-a/risk-distribution.md)）；見下方「匯出模型檔」。
- `synthetic.py`、`test_*.py`：不讀 `IOT/` 的合成測試（已知偏態、異質變異的世界與其精確分布）。

面板的切分日期由 `rhr_common.panels` 的選用參數 `splits` 傳入，預設值逐列重現 Wave 5 面板。

## 匯出模型檔（`risk-model.v2`）

```bash
# 合成資料（可分享，寫入 out/，不覆寫既有檔；--out 可指定路徑）
PYTHONPATH=track-b python -m rhr_distribution.export model-synthetic [--out PATH]
# 真實資料（授權環境；需凍結的 PROTOCOL.md 與 complete 的 tune run；重新擬合 D1 並核對與 tune 記錄一致；
# 只寫入 .private/runs/<run_id>/risk_model_v2.json，另有 run.json／manifest.json）
PYTHONPATH=. python -m rhr_distribution.export model-real --run-id risk-v2-001 --tune-run tune-001
```

真實資料的檔案含由受限資料衍生的值（參考列是 train 的特徵列），與其他真實輸出一樣不得移入追蹤目錄。

## 指令

從含有 `rhr_common` 等套件的目錄執行（本倉庫為 `track-b`；Terra 為 checkout 根目錄）。測試需要 `lightgbm`、`scikit-learn`、`scipy`、`pyarrow`（不需要 `torch` 或 `shap`）。

```bash
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
export PYTHONPATH=track-b

python -m unittest discover -s track-b/rhr_distribution -t track-b -p 'test_*.py' -v

# 授權環境（Terra）；輸入為 rhr_inputs_v2 的 v2-001（manifest 必須為 complete）
python -m rhr_distribution.run gate --run-id gate-001
# PROTOCOL.md 已凍結（檔頭為 Frozen），可執行：
python -m rhr_distribution.run tune --run-id tune-001 --gate-run gate-001
python -m rhr_distribution.run evaluate --run-id eval-001 --tune-run tune-001
# 描述性的敏感度特徵集（F4），使用新的 run id：
python -m rhr_distribution.run tune --run-id tune-f4-001 --gate-run gate-001 --features F4
python -m rhr_distribution.run evaluate --run-id eval-f4-001 --tune-run tune-f4-001 --features F4
```

`gate` 只輸出計數、缺值率、面板重構檢查（預設切分須逐列重現 Wave 5 面板）與整數格點檢查，並決定保留的閾值集合。`tune` 只載入 train 與 validation。`evaluate` 重新擬合並核對與 `tune` 一致後才計分 test，另寫出 `distributions.npz`（test 的逐列類別機率與鍵，僅限 `.private/`）。真實資料輸出一律寫入 `.private/`，不得移入追蹤目錄。
