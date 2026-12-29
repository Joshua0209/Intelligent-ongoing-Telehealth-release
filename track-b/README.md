# Track B Experiments

本目錄只保留期末報告用到的實驗，以及它們共用的程式。所有實驗與 [AGENTS.md](AGENTS.md) 的隱私、防洩漏與可重現規範綁定。

> **重要界線**：目前所有研究結果皆為歷史資料上的探索性分析或 chronological development evaluation，**不是**臨床驗證、因果證據或可直接部署的醫療預警。

## 結構

```text
track-b/
  requirements.txt            # 實驗與合成測試的相依套件
  rhr_common/                 # 跨實驗共用的程式與它們的合成測試
  rhr_inputs_v2/              # 輸入準備：gate 與 prepare 的入口、protocol、驗證紀錄
  rhr_distribution/           # 次日 RHR 偏離的分布預測，與上線模型檔的匯出
  rhr_distribution_short/     # 7 天基準的版本（上線的模型）與它的環境檢定
  rhr_distribution_env/       # 環境特徵檢定（Wave 12 的窗口）
  sensor_station_agreement/   # Track A 感測器與測站的差異
  _template/                  # 新實驗的範本
```

實驗之間不互相複製程式：共用的部分在 [rhr_common/](rhr_common/README.md)，實驗目錄只放自己的設計、流程與文件。

## 報告用到的實驗

- **[次日 RHR 偏離的分布預測（Wave 12）](rhr_distribution/README.md)**：預測 `Δ = RHR_{t+1} − 個人基準` 的整個分布（固定 1 bpm、對稱 20 類），與個人歷史、回歸到平均加經驗殘差等基準比較，並和直接預測事件機率逐列比較，同時檢查分布的校準與寬度。[Protocol](rhr_distribution/PROTOCOL.md) 已凍結 v1.0（2026-12-21），凍結前只執行了計數用的 `gate-001`；`tune`、`evaluate` 各執行一次，見 [validation](rhr_distribution/VALIDATION.md)。切分為 train 至 2022-12-30、validation 2023 上半年、test 2023-07 起，不是未碰過的 holdout；編號為暫定。`export.py` 把 D1 匯出成雲端使用的模型檔 `risk-model.v2`。
- **[短窗口變體：用少量資料就能預測的次日 RHR 分布](rhr_distribution_short/README.md)**：只改窗口，其餘同 Wave 12——個人基準改為最近 7 天的滾動中位數（至少 5 天有值）、行為基準改為前 14 天（至少 3 天）——讓只累積了十幾天資料的上線參與者也有預測。[Protocol](rhr_distribution_short/PROTOCOL.md) 已凍結 v1.1（2026-12-23，事後修訂一個值，見 PROTOCOL §6），`gate`、`tune`、`evaluate`（`eval-001`）與 `export` 已於 2026-12-23 在授權環境執行；匯出的模型就是正式環境每天執行的版本，結果見[期末報告](../docs/report/report.pdf)第 7 節。標籤相對的是這個變體自己的基準，不與 Wave 12 的分數比較大小。
- **環境特徵檢定**：回答上線模型（`S + G`，不含環境）為什麼不加環境，比較 `S + G + E` 與 `S + G` 的整個分布（RPS 為主，另有隔日新偏高事件的 AUROC），以三個安慰劑判斷增益是否歸因於環境，並以相對 ΔRPS 的區間檢查是否排除 ≥ 1% 的實用增益；另有 oracle 上界、位置／尺度拆解與只補 `F4 + E` 的描述性穩健性檢查。報告引用的是 7 天窗口的版本：[PROTOCOL_ENV.md](rhr_distribution_short/PROTOCOL_ENV.md)（凍結 v1.1，2026-12-23），程式在 `rhr_distribution_short/env_run.py`，重用 [rhr_distribution_env](rhr_distribution_env/README.md)（Wave 14，Wave 12 的 28 天窗口，[protocol](rhr_distribution_env/PROTOCOL.md) 凍結 v1.0，2026-12-23）的檢定。兩者是各自登記的檢定族，不合併校正。
- **[Track A 感測器與測站的差異](sensor_station_agreement/README.md)**：Track A 的 UNO（DHT22 溫度、溼度）與署屬測站逐時比較，描述偏差、誤差與日內振幅，並以露點拆開溫度與水氣。[Protocol](sensor_station_agreement/PROTOCOL.md) 已凍結 v1.0，事後修訂為 v1.1（刪除小時級延遲掃描），[報告](sensor_station_agreement/reports/REPORT.md)已發布；不是準確度評估：沒有同地參考儀器，擺放位置與距離混在差異裡。
- **[輸入準備](rhr_inputs_v2/README.md)**：以授權環境的原始資料建出上面三個預測實驗共用的 `v2` 輸入（Garmin 日欄位、空品日資料、靜態問卷），並核對與第一版輸入逐格一致；準備流程已在 Terra 完成，見 [validation](rhr_inputs_v2/VALIDATION.md)。

此前還有其他探索與模型比較的實驗，報告沒有引用，已從本倉庫移除；上面各實驗的結果只依賴留下來的程式。真實結果仍只在授權環境的 `.private/`。

## 建立新實驗（Standard Template）

新增實驗時，請複製 [_template/](_template/README.md) 建立 `track-b/<experiment_name>/`：

```text
track-b/<experiment_name>/
  README.md          # 實驗目的、環境依賴、執行指令（禁止放個資）
  PROTOCOL.md        # 凍結的研究問題、切分、baselines、指標、失敗/停止條件
  VALIDATION.md      # 合成資料測試覆蓋範圍與驗證結果
  *.py               # 模組化程式（遵守 ruff.toml）
  test_*.py          # 不依賴 IOT/ 的單元測試（或 --self-test）
  reports/           # 僅放通過揭露檢查的聚合報告（.md / .json / .png，禁止 .csv）
```

兩個以上的實驗用到的輔助程式放進 [rhr_common/](rhr_common/README.md)，不要從別的實驗目錄 import 輔助函式。

## 規範檢查清單（所有 Agent 必檢）

1. 先撰寫並凍結 `PROTOCOL.md`，再寫實驗程式與跑模型。
2. Agent 禁止讀取或提交 `IOT/`、`.private/` 的受限內容；授權研究執行器才可讀資料，且原始列不出現在 stdout。`.csv`、`.parquet`、`.db` 不能入庫。
3. 任何輸出個資、站點映射或中間 array 的路徑都必須強制落於 `.private/<experiment>/<run_id>/`（含 resolved-path / symlink 檢查），以 exclusive 建立並寫入 provenance manifest；禁止覆寫或隱匿失敗。
4. 提交前執行：
   ```bash
   python3 tools/ci/check_paths.py --base origin/main
   python3 tools/ci/check_links.py
   uvx ruff@0.14.10 check .
   ```

5. 執行本實驗及受影響呼叫端的合成測試；指令見各模組 README。新增／修改程式與 fixture 會觸發 [實驗 CI](../.github/workflows/_track-b-experiments.yml)，不讀取真實資料。
