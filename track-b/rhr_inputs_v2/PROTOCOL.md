# Experiment Protocol: 延伸輸入與共用特徵庫（rhr_inputs_v2，Wave 8/8g/9/10 的資料準備規格）

> **Status**: **Frozen v1.0（2026-12-19）**；凍結前只執行了僅含計數與缺值率的 `gate-001`、`gate-002`（見 [VALIDATION.md](VALIDATION.md)；`gate-001` 後因雨量編碼修改 §3 的雨量規則）。本檔是**資料準備規格**，不是模型實驗：不計算任何模型表現、不比較任何特徵的預測力。遵守 [AGENTS.md](../AGENTS.md)：真實資料只在授權環境（Terra）由 runner 讀取，輸出留在 `.private/`，追蹤檔不含真實數字、參與者 ID 或測站對應。

## 0. 目的

Track B 的下一日 RHR 升高（onset）預報目前是 S+G logistic。後續四個模型實驗（樹模型、序列模型、長時距預報、環境解釋）需要同一份**更豐富的輸入**與**同一套特徵函式**，否則各實驗的差異可能只是資料處理不同。本模組：

1. 從原始 Garmin、2014–2024 測站空氣與臨床／氣候問卷表建立 `v2` 輸入（只加欄位，不改 v1 已有欄位的值）；
2. 提供 `rhr_common/panels.py`：延伸面板與特徵家族；
3. 公開日曆（`calendar_tw.json`，追蹤檔，非隱私）。

## 1. 輸入與輸出

- **Garmin**：`IOT/2020_Garmin_elder/Garmin_2020_2024_combined.csv`（26 欄，每人日一列）。
- **空氣**：`IOT/01_SHARED_DATA/AirPollution_Taiwan/daily_long_with_station_geo/daily_long_YYYY_geo.parquet`，2014–2024；測站集合＝`mapping.csv` 的 10 個測站（與 v1 相同）。
- **靜態**：`IOT/2020_Garmin_elder/2020_Garmin.csv`（寬表，只讀白名單欄位，見 §4）。
- **對應**：`rhr_inputs_v2/.private/inputs/mapping.csv`（不複製，只記錄路徑與 SHA-256）。
- **輸出**（Terra，`.private/inputs/v2-001/`，exclusive 建立）：`garmin_daily_v2.csv`、`air_daily_v2.csv`、`static_v2.csv`、`audit.json`（僅計數、日期範圍、缺值率、連結計數、與 v1 的等同檢查）、`run.json` 與 `manifest.json`（`complete`／`failed`／`withheld`）。`run.json` 記錄 `source_sha256`（本模組與被引用的實驗模組）、本 PROTOCOL 的 SHA-256、所有輸入檔的 SHA-256、套件版本、切分日期。無隨機性，無種子。

## 2. Garmin v2

- **v1 欄位**（`rhr, steps, stress, sleep_hours`）直接由 `rhr_common.garmin.clean_garmin` 產生，並**斷言與 `rhr_inputs_v2/.private/inputs/v1/garmin_daily.csv` 逐格完全相等**（key 集合相同、數值差 0、已知／未知狀態相同）。不符即停止，`manifest` 記為 `failed`。
- **新欄位**（未知是 NaN，不是 0）：非正的心率（`hr_min, hr_max, hr_avg`）→ NaN；負的計數（`distance_m, floors, stress_max`）與負的時長 → NaN；時長一律換成小時：`stress_total_h, rest_stress_h, activity_stress_h, low_stress_h, medium_stress_h, high_stress_h, sleep_deep_h, sleep_light_h, sleep_rem_h, sleep_awake_h, sleep_unmeasurable_h`。總睡眠未知（v1 規則：≤ 0）的日子，睡眠分期與 `sleep_start_hour` 一律為 NaN。`stressqualifier` 不輸出。
- **`sleep_start_hour`**：`starttimeinseconds` 是 Unix epoch（UTC）秒數（`gate` 之前的聚合檢查：以 UTC 解讀，在地時間（UTC+8、無日光節約）的中位數約 23:20，符合就寢時間；以在地時間直接解讀則會落在下午，不合理）。輸出為在地時鐘小時、**12–36 尺度**（00:30 記為 24.5），避免就寢時間在午夜斷裂；與規格字面（0–24 時鐘小時）的差異只在這個編碼選擇，已記錄。

## 3. 空氣 v2

- 欄位：`station, date, temperature, pm25, no2, co, location_changed, temp_min, temp_max, rh, pm10, o3, so2, wind_speed, rainfall`。
- **v1 規則原樣沿用**（第一版的 `prepare`）：只取 `mapping.csv` 的測站；當日有效＝`n_valid ∈ [18, 24]` 且 `n_distinct_hours ≤ 24`，值＝`daily_mean_18h`；本地日曆日（Asia/Taipei）；`location_changed`＝地理版本在 2014–2019 基準期未出現過。新增頻道 `rh, pm10, o3, so2, wind_speed` 套用同一規則；`temp_min`／`temp_max` 取 `AMB_TEMP` 的 `daily_min`／`daily_max`（同一有效規則）；`rainfall` 取每日數值小時的雨量和（`rainfall_sum_available`）；來源在 2014–2017 年把無降雨小時標為特殊值（`n_special`；依環保署編碼推論為 `NR`＝無降雨，聚合檢查：這些日的數值小時數為 0 且 `n_special` 為 24），這些小時視為「已知且為 0 mm」的小時：當日有效＝`n_valid + n_special ∈ [18, 24]` 且 `n_distinct_hours ≤ 24`，全為 `NR` 的日子是有效的 0。已知小時為 18–23 的日子，雨量和是下界（與其他頻道的 18 小時規則同精神；`audit` 記錄這類測站日數）。**gate-001 的缺值率顯示**：若只用 `rainfall_sum_24h`（僅在 24 小時全為數值時非空），2014–2017 基準期幾乎全缺（來源當時的 `NR` 編碼），所以本規則是 gate 強制的修改（gate-002 起使用）。
- **與 v1 等同**：`temperature, pm25, no2, co, location_changed` 在 v1 的所有測站日上與 `rhr_inputs_v2/.private/inputs/v1/air_daily.csv` 的最大絕對差 < 1e-9（v1 的每個測站日必須存在於 v2；v2 可多出只有新頻道的測站日，計數記錄）。不符即停止。

## 4. 靜態共變數

- 只讀白名單欄位：`sex, age, ageg, bmi, bmig, htn, dm, heartdz, pasetotalscore, pasetotalscoreg`，以及氣候問卷 `Number of adaptive behaviors`、`經常在意天氣`、`A3.　針對非常炎熱天氣對健康狀況的影響評分`、`A4_15.　吹冷氣(包括自家與公共場所)`、`A4_05.　天氣炎熱自我適應方法_待在室內或家裡`，輸出名稱為 `sex, age, ageg, bmi, bmig, htn, dm, heartdz, pase_total, pase_group, n_adaptive, weather_care, heat_score, use_aircon, stay_home`。問卷文字欄位**永遠不輸出**（讀取時 `usecols` 即限定白名單，匯出前再斷言欄位集合與數值型別）。
- **連結**：人員鍵＝同列 `ID, IDx, IDxx, IDu, IDuu` 中第一個非空值，與 Garmin `participant_id` 做字串精確比對。同列非空鍵彼此不一致的列計入 `ambiguous_rows` 並排除。`gate` 的聚合探查顯示五個 ID 欄位在有值處指向同一組人員。報告計數：配對、寬表有而 Garmin 無、Garmin 有而寬表無、模糊列。
- **每人一個值**：非空值的眾數（並列取最小）；跨列變動的人數逐欄計數並旗標。二元欄位需為 0/1（違反者計數）。
- `Z` 家族在面板上以 `z_` 前綴加入；沒有靜態記錄者為 NaN。

## 5. 日曆（`calendar_tw.json`，公開、追蹤）

- 資料來源（DGPA 行政院人事行政總處「中華民國政府行政機關辦公日曆表」，政府資料開放平臺資料集 14718，民國 108–113 年 CSV；網址記錄於 JSON）：`off_days`（放假＝旗標 2，含週末）、`holidays`（有節日備註的放假日：節日、補假、調整放假）、`makeup_workdays`（旗標 0 的週末日）。**春節初一**＝「農曆除夕」備註日的次日（2019–2024 共 6 個）。
- **颱風停班停課**：臺北市政府人事處「歷次天然災害停班停課訊息」（臺北市轄區全日停止上班及上課），2019–2024 共 9 日，已對照原始頁面；只列全日、全市，半日或部分地區（如 2024-10-25、2024-11-01）不列。2021-09-12 原表用語為「已達停止上班及上課標準」（週日）。
- `calendar_days(calendar)` 回傳 `date, holiday, off_day, makeup_workday, lny_day, typhoon`；若颱風清單不可用，`typhoon` 為 NaN 且 `c_typhoon_t1` 欄不產生。

## 6. 特徵家族（`rhr_common/panels.py`）

起點 `t` 的特徵只用 `≤ t` 的資料（`EO` 例外、前綴 `eo_`）。所有個人尺度與門檻只用 train（`≤ 2021-12-30`）擬合；氣候基準與環境尺度只用 2014–2019。

| 家族 | 欄位前綴 | 定義 |
| --- | --- | --- |
| Wave 5 | `S, G, P90, P180` | `rhr_common.panels.feature_sets` 原樣（面板 key 與 Wave 5 欄位值逐格斷言相等） |
| `Gp` | `gp_` | 12 個額外 Garmin 變數（`hr_min, hr_max, hr_avg, distance_m, floors, stress_max, high_stress_h, rest_stress_h, sleep_deep_h, sleep_rem_h, sleep_awake_h, sleep_start_hour`）的個人異常（個人前 60 日中位數、train IQR 尺度；與 Wave 3 `personal_anomalies` 同算法），t 日值與 t−2..t 平均（至少 2 日）；IQR 為 0 的變數移除並記錄 |
| `V` | `v_` | RHR 動態（`dev0 = RHR_t − b_t`）：近 7／28 日 `dev0` 的 SD（至少 4／14 個有效日）、t−6..t 的 RHR OLS 斜率（≥ 4 個有效日）、近 7 日最大 `dev0`、距上次 `dev0 ≥ 3` 的天數（上限 90；歷史中從未出現為 NaN，並有 `v_since3_seen` 指示）、結束於 t 的連續 `dev0 ≥ 3` 長度、近 7／28 日 RHR 缺失日數（只計已有紀錄的日曆日） |
| `C` | `c_` | 日曆（事先公告，故 t 時已知）：t 與 t+1 是否為節日（`c_holiday_t0/t1`）、是否放假（`c_off_t0/t1`，含週末與補班）、t+1 到最近春節初一的天數（夾限 ±14，正為未來）、t+1 是否颱風停班停課（`c_typhoon_t1`，前一晚宣布，視為 t 時已知）、t+1 年內日的 sin/cos |
| `X` | `x_`, `xs_` | 同日族群訊號（留一法，只用 t 當日其他人）：其他人中 `dev0` 已知者的 `dev0 ≥ 3`、`≥ 5` 比例、`dev0` 平均、人數；少於 5 位其他人為 NaN；同測站版本（`xs_`，僅單一測站受試者）至少 3 位其他人；另有 t−2..t 的平均（`_3d`）。群體含所有有 Garmin RHR 的受試者 |
| `E` | `e_` | 10 頻道（`temperature, rh, pm25, pm10, no2, co, o3, so2, wind_speed, rainfall`；雨量先 `log1p`）的測站日氣候異常（2014–2019 同站 ±15 日中位數為氣候值，基準期 IQR 為尺度，IQR 為 0 的頻道移除並記錄）在滯後區塊 `[0,1], [2,6], [7,13], [14,29]` 的均值（需 80% 有效日）；事件特徵：氣溫降幅 t−1→t、t−3→t（°C，正為下降）、日溫差、熱事件連續長度（氣溫異常 ≥ train 期 p90）、冷事件連續長度（≤ p10）、體感溫度（Steadman 簡化式 `T + 0.33e − 4`，不含風速）異常的 `[0,1]` 均值 |
| `Ep1092/1456/1820` | `ep<m>_` | 與 `E` 完全相同的建構，套用在往後移 `m` 天（皆為 7 的倍數）的測站序列：t 日的值＝真實特徵在 `t−m` 的值 |
| `EO`（oracle） | `eo_` | t+1 氣溫異常、t→t+1 氣溫降幅、t+1 體感溫度異常、t+1 PM2.5 異常；**絕不混入非 oracle 特徵集** |
| `Z` | `z_` | §4 的靜態共變數 |

**測站規則**：同 Wave 5（`single_station_persons`；2022 年起假設居住測站不變，未驗證）。**面板**：`extended_panel(inputs)` 回傳與 Wave 5 `build_panel` 完全相同的列與欄位（斷言），加上以上欄位；`require_label=False` 另保留「標籤未知」的起點（`delta`、`y*` 為 NaN；`heat_z` 仍以 train 內標籤已知的起點標準化，所以特徵不受旗標影響）。**`daily_channels(inputs)`**：單一測站受試者的人日表（日曆完整），含 `rhr, baseline, dev0`、`g_*`／`gp_*` 個人異常、測站日 `env_*`（t 日值）與安慰劑 `envp<m>_*`、當日日曆事實。

## 7. 切分與擬合規則

`train` 2020-05-28 至 2021-12-30；`validation` 2022-01-01 至 2022-06-29；`test` 2022-07-01 至 2024-09-16（同 Wave 5/6）。本模組不擬合任何預測模型；`Gp` 尺度、環境熱／冷門檻只用 train，環境氣候值與尺度只用 2014–2019。測試窗被先前波次看過：下游只稱「時間順序開發回測」。

## 8. Gate（counts only，凍結前）與停止條件

`gate` 在記憶體內建立輸入、執行 v1 等同檢查與 Wave 5 面板等同斷言，只輸出計數：各家族在 train／validation／test 的缺值率、各切分人數、靜態覆蓋（人數 < 10 的格不揭露）、連結計數、Wave 6 key 計數（測試窗 K=3 至風險 14,782／onset 1,762；K=5 至風險 16,429／onset 660，必須完全相符）。

**停止條件**：v1 等同檢查不符；面板 key 或 Wave 5 欄位不相等；Wave 6 key 計數不符；任何靜態文字欄位出現在輸出；→ `failed`，不重跑挑選結果。因 gate 結果被迫改變的事項（如移除零 IQR 頻道）只記錄於 VALIDATION，不改規格以外的東西。

## 9. 版本

- v1.0（2026-12-19）：本檔。凍結後只有 `prepare` 一次產生 `v2-001`；若 `prepare` 在產生任何輸出前當機，記錄並用新 run id 重跑。
