# Track A 感測器與氣象署測站的差異

Track A 的 UNO 上 DHT22 量到的溫度與相對溼度，和署屬測站同一時刻的觀測差多少？本實驗以 2026-12-14 至 12-20 的逐時配對回答：偏差、平均絕對差、一致界線、各時段與日內振幅，並把溼度的差異拆成「溫度不同」與「水氣不同」（露點），再和測站彼此之間的差異比。

**狀態：** [PROTOCOL.md](PROTOCOL.md) 已凍結 v1.0（2026-12-21），`fetch-station`、`fetch-sensor`、`analyze` 各執行一次；事後修訂為 v1.1，刪除沒有物理依據的小時級延遲掃描，以 `analysis-003` 在同一批快照上重跑（紀錄見 [VALIDATION.md](VALIDATION.md)）。通過揭露檢查的聚合報告：[reports/REPORT.md](reports/REPORT.md)（表格由 `publish` 產生，「觀察」一節為人工撰寫）、[reports/summary.json](reports/summary.json)。評估窗 2026-12-14 至 12-20，兩台 UNO 的溫度與主要參考站相差約 5 °C、溼度約 36 %RH、露點約 3.5 °C，遠大於測站彼此的離散。

**界線：** 這是感測器與測站讀值的差異，不是感測器準確度。沒有同地的參考儀器，擺放位置、與測站的距離、自熱與時間對位都混在差異裡；不涉及健康、因果或預報。感測器位置與測站的對應不寫進倉庫。

## 資料

- **感測器**：雲端遙測庫 `insight_pi_5m`（Pi 時鐘已同步、品質有效的五分鐘彙總），以唯讀角色 `telehealth_reader` 讀取。該表不受 `telemetry_point` 30 日保留期限影響。
- **測站**：氣候觀測資料查詢服務（CODiS）的逐時報表，參考站集合見 PROTOCOL 第 2 節。

## 檔案

- `agreement.py`：露點、偏差與誤差、日區塊 bootstrap、時段、日內振幅、站間離散（純 numpy）。
- `sensor.py`、`station.py`：感測器五分鐘桶與對位視窗、CODiS 回應的驗證與時間格；`study.py`：凍結的分析與揭露門檻；`report.py`：釋出檢查與 Markdown；`run.py`：入口。
- `synthetic.py`、`test_*.py`：合成資料與測試，不連資料庫、不連網路。

## 指令

從含有 `rhr_common` 等套件的目錄執行（本倉庫為 `track-b`）。相依 `numpy`；`fetch-sensor` 另需 `psycopg[binary]`。

```bash
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
export PYTHONPATH=track-b

python -m unittest discover -s track-b/sensor_station_agreement -t track-b -p 'test_*.py' -v

# 授權環境：先開 SSM port-forward（track-a/cloud/deploy/aws/tunnel.sh，預設 localhost:15432）
export TELEHEALTH_READER_PASSWORD="$(AWS_PROFILE=telehealth aws secretsmanager get-secret-value \
    --secret-id telehealth/reader-password --query SecretString --output text)"
python -m sensor_station_agreement.run fetch-sensor  --run-id sensor-001
python -m sensor_station_agreement.run fetch-station --run-id station-001
python -m sensor_station_agreement.run analyze --run-id analysis-001 --sensor-run sensor-001 --station-run station-001
python -m sensor_station_agreement.run publish --run-id analysis-001   # 審閱 .private/ 後才執行
```

輸出（原始快照、逐小時配對）一律在 `.private/runs/<run_id>/`，不得移入追蹤目錄；`publish` 只複製通過門檻的聚合摘要到 `reports/`，且不覆寫既有檔案。
