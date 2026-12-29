# Wave 12 短窗口變體：用少量資料就能預測的次日 RHR 分布

[PROTOCOL.md](PROTOCOL.md)（已凍結 v1.1，2026-12-23；§6 記錄事後修訂） · [Wave 12](../rhr_distribution/README.md) · [部署的換模型步驟](../../docs/track-a/risk-forecast.md#換模型版本)

Wave 12 的模型要最近 28 天裡至少 20 天有 RHR、行為基準要 60 天裡 40 天，剛開始累積資料的參與者因此沒有預測。這個變體只改窗口：個人基準是**最近 7 天的滾動中位數、至少 5 天有值**，行為基準是前 14 天中位數（至少 3 天）；其餘（21 個 `sg-v1` 特徵、20 類、切分、D1 的 LightGBM、評估）都和 Wave 12 一樣。模型檔把窗口寫在 `feature_params.spec`，雲端依它算特徵，不需要改雲端程式。

只做預測評估，示意用，不是診斷。

## 檔案

- `panel.py`：短窗口的設定（`SHORT_WINDOWS`）與載入面板的函式；面板就是 `panels.extended_panel` 加上這四個窗口，所以環境族（`E`、安慰劑、`EO`）與 F4 的族在短窗口上也存在。`gate` 的回歸檢查沿用 Wave 12 的：用預設窗口重建，必須重現 Wave 5 的面板。
- `run.py`：`gate`、`tune`、`evaluate`（呼叫 Wave 12 的 `execute`，換掉載入面板的函式）與 `export`（呼叫 Wave 12 的 `export.build_real`）。輸出寫入本目錄的 `.private/runs/<run_id>/`，不覆寫。
- `test_panel.py`：不讀 `IOT/` 的合成測試。
- `PROTOCOL_ENV.md`、`env_run.py`、`test_env_run.py`：[Wave 14](../rhr_distribution_env/README.md) 的環境特徵檢定（`S + G + E` 對 `S + G`）換成這裡的短窗口；protocol 已凍結 v1.1（2026-12-23），規格只列與 Wave 14 的差異。`env_run.py` 重用 Wave 14 的 `run.execute`，配對的是本目錄 `.private/runs/` 裡這條鏈自己的 `gate-001`、`eval-001`、`tune-001`、`tune-f4-001`，結果只留在授權環境。這是另一個獨立登記的檢定族，只回答「基準改成 7 天後，環境有沒有用」的結論是否改變；上線的模型仍是 `S + G`，雲端沒有環境輸入。
- `run.py` 的 `tune --features F4` 擬合 F4 特徵集，供上面的基底重現關卡使用。
- 窗口是 `design.Settings` 的四個欄位（`baseline_days`、`min_baseline_days`、`behavior_days`、`min_behavior_days`，預設是 Wave 12 的 28／20／60／40）；既有程式只多了帶預設值的參數，Wave 12 的結果不變。

## 重訓與匯出（授權環境，Terra）

從含有 `rhr_common` 等套件的目錄執行；輸入為 `rhr_inputs_v2` 的 `v2-001`（manifest 必須是 `complete`）。測試需要 `lightgbm`、`scikit-learn`、`scipy`、`pyarrow`。

```bash
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
export PYTHONPATH=.        # Terra；本倉庫為 PYTHONPATH=track-b

python -m unittest discover -s rhr_distribution_short -t . -p 'test_*.py' -v

python -m rhr_distribution_short.run gate     --run-id gate-001
python -m rhr_distribution_short.run tune     --run-id tune-001 --gate-run gate-001
python -m rhr_distribution_short.run evaluate --run-id eval-001 --tune-run tune-001     # 可選：要報告 test 才跑
python -m rhr_distribution_short.run export   --run-id risk-short-001 --tune-run tune-001
```

- 窗口用 `--baseline-days 7 --min-baseline-days 5 --behavior-days 14 --min-behavior-days 3`（預設值，四個指令要一致；`export` 會拒絕和 `tune` 窗口不同的組合）。
- `export` 的輸出是 `.private/runs/risk-short-001/risk_model_v2.json`（`model_id` 預設 `lgbm-d1-short`，`--model-id` 可改）。它含由受限資料衍生的值，不得進 Git；怎麼放上雲端見[換模型版本](../../docs/track-a/risk-forecast.md#換模型版本)。
- `evaluate` 不是匯出的前置條件（匯出只需要 `tune`）；要拿結果寫報告才跑，而且 test 只看一次。
