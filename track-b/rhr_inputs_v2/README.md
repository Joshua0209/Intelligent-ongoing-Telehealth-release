# rhr_inputs_v2: 輸入準備

次日 RHR 分布預測的三個實驗（[Wave 12](../rhr_distribution/README.md)、[短窗口變體](../rhr_distribution_short/README.md)、[環境檢定](../rhr_distribution_env/README.md)）共用的輸入。**不是模型實驗**：不計算任何預測表現；規格見 [PROTOCOL.md](PROTOCOL.md)（資料準備規格），驗證紀錄見 [VALIDATION.md](VALIDATION.md)。

這個目錄只有入口（`run.py`）與文件。準備流程、特徵與面板的程式在 [rhr_common/](../rhr_common/README.md)：`prepare.py`（建輸入、與 v1 核對、計數用的 gate）、`garmin.py`、`air.py`、`static.py`、`environment.py`、`panels.py`。

## 提供什麼

- **`v2` 輸入**（Terra，`.private/inputs/v2-001/`）：`garmin_daily_v2.csv`（v1 欄位 + 心率、距離、樓層、壓力時長、睡眠分期、就寢時刻）、`air_daily_v2.csv`（v1 的 4 頻道 + 氣溫極值、濕度、PM10、O₃、SO₂、風速、雨量）、`static_v2.csv`（人口學／臨床／氣候問卷的數值欄位）。v1 欄位與 v1 檔逐格相等（準備時斷言）。
- **`rhr_common/panels.py`**：`load_inputs`、`extended_panel`（Wave 5 面板的列與欄位 + 新家族欄位）、`families`、`calendar_days`、`fit_info`。
- **`rhr_common/calendar_tw.json`**（公開、追蹤）：2019–2024 年政府辦公日曆（放假、補班）、春節初一、臺北市颱風停班停課日；來源網址在 JSON 內，產生程式是 `common/build_calendar.py`。
- **`rhr_common/synthetic.py`**：`make_inputs(seed)` 產生與真實欄位完全相同的合成 `Inputs`（經由真正的準備程式碼），測試可離線進行。

## 用法

```python
from rhr_common import panels, synthetic

inputs = synthetic.make_inputs(0)              # 真實：panels.load_inputs(".../.private/inputs/v2-001")
panel = panels.extended_panel(inputs)          # 與 Wave 5 build_panel 同 key 與同欄位值 + 新欄位
fam = panels.families(panel)                   # S, G, P90, P180, Gp, V, C, X, E, Ep1092, Ep1456, Ep1820, EO, Z
```

欄位前綴：`gp_`、`v_`、`c_`、`x_`／`xs_`、`e_`、`ep1092_`／`ep1456_`／`ep1820_`、`eo_`（oracle，絕不混入其他集合）、`z_`。真實缺值保留為 NaN。

## 授權環境需要的檔案

下列檔案放在本目錄的 `.private/inputs/`，不進 Git；產生它們的程式不在本倉庫：

- `mapping.csv`：參與者與測站的對應（`participant_id`、`station`、`date`）。`panels.load_inputs` 讀它；`run.py` 只記錄路徑與 SHA-256。
- `v1/garmin_daily.csv`、`v1/air_daily.csv`：第一版準備的 Garmin 與空品日資料。`prepare` 用它們核對 v2 的 v1 欄位逐格相等；只在準備時需要。

## 指令

從含有 `rhr_common` 等套件的目錄執行（本倉庫為 `track-b`；Terra 為 checkout 根目錄）。

```bash
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
export PYTHONPATH=track-b

python -m unittest discover -s track-b/rhr_inputs_v2 -t track-b -p 'test_*.py' -v
python -m unittest discover -s track-b/rhr_common -t track-b -p 'test_*.py' -v

# 授權環境（Terra）：先 gate（只輸出計數），凍結 PROTOCOL，再 prepare 一次
python -m rhr_inputs_v2.run gate --run-id gate-001
python -m rhr_inputs_v2.run prepare --run-id v2-001
```

輸出只寫入本模組的 `.private/`（exclusive、不覆寫），並記錄 `source_sha256`、輸入檔 SHA-256 與 PROTOCOL 的 SHA-256。

## 限制

- 2022 年起的測站對應假設居住地不變（未驗證）；測試窗已被先前波次看過，下游只稱「時間順序開發回測」。
- 颱風停班停課只涵蓋臺北市全日停班停課，其他縣市不同；問卷靜態欄位為單次調查，可能與後續狀態不同。
