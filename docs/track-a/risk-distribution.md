# Track A：隔天靜息心率的分布預測

[預測的營運說明](risk-forecast.md) · [Grafana](../../track-a/cloud/grafana/README.md) · Track B Wave 12（`track-b/rhr_distribution`，在 `main`）

把 Track B Wave 12 的 D1（LightGBM 多類別）接到 Grafana：預測「明天 RHR 比個人基準高低多少」的整個分布，不只是「高 ≥k bpm」的機率。**示意用，不是診斷，也不是醫療建議。**

## 這份文件的角色

它同時是設計與各部分的契約：研究端的匯出工具、雲端的模型引擎、資料表與視圖、儀表板各自照這裡的欄位與格式寫。下面的格式一旦改動，四個部分都要跟著改。

## 資料流

```mermaid
flowchart LR
  A[wearable_summary_attributed\nwearable_sleep_effective] --> B[wearable predict\n每日一次]
  M[(模型檔\nrisk-model.v2)] --> B
  B --> C[(risk_distribution)]
  C --> D[risk_distribution_attributed\n視圖]
  D --> E[Grafana：RHR 預測頁]
```

- 預測仍是批次工作，Grafana 只讀視圖。輸入只經由歸屬視圖讀；模型檔不提交，由 `--model` 或 `TELEHEALTH_RISK_MODEL_FILE` 交給任務。
- 特徵是研究端的 `sg-v1`（Wave 5 的 `S + G`，21 欄）：`dev0..dev6`、`dev_mean7`、`scale`、`wd1..wd6`、`g_sleep_hours`、`g_sleep_hours_3d`、`g_steps`、`g_steps_3d`、`g_stress`、`g_stress_3d`。

## 類別與座標

與 Wave 12 相同：`k = floor(Δ)` 截尾在 `[−10, 9]`，共 20 類，`Δ = RHR_{t+1} − b_t`，`b_t` 是含當天的最近若干天 RHR 中位數（可為半整數）；天數由模型檔的 `feature_params.spec` 決定：Wave 12 是最近 28 天、至少 20 天有值，[短窗口變體](../../track-b/rhr_distribution_short/README.md)是最近 7 天、至少 5 天。`RHR_{t+1}` 是整數，所以

- `rhr_offset = ceil(b_t)`，類別 `i`（`0..19`，`i = k + 10`）對應絕對 RHR `rhr_offset + k = rhr_offset + i − 10` bpm。
- 第 0 類是「`≤ rhr_offset − 10`」，第 19 類是「`≥ rhr_offset + 9`」；計算期望值與分位數時兩端各以端點的 bpm 計。
- **RHR 期望值** = `Σ p_i · (rhr_offset + i − 10)`。**P10／P90** = 累積機率第一次 ≥ 0.1／≥ 0.9 的 bpm（整數）。

## 模型檔 `risk-model.v2`（JSON，受限輸出，不提交）

```json
{
  "schema": "risk-model.v2",
  "model_id": "lgbm-d1", "model_version": "…", "description": "…",
  "feature_set": "sg-v1",
  "feature_params": {"spec": {…}, "behavior_scales": {…}},
  "distribution": {"classes": 20, "low": -10, "high": 9},
  "groups": {"today": ["dev0"], "previous": ["dev1", …, "dev6", "dev_mean7"], "variability": ["scale"],
             "weekday": ["wd1", …, "wd6"], "sleep": ["g_sleep_hours", "g_sleep_hours_3d"],
             "steps": ["g_steps", "g_steps_3d"], "stress": ["g_stress", "g_stress_3d"]},
  "reference": {"rows": [ {"dev0": 0.5, "scale": 2.1, "g_steps": null, …}, … ]},
  "model": {"type": "lgbm-multiclass", "payload": {
      "n_class": 20,
      "features": ["dev0", …],
      "trees": [ {"class": 0,
                  "split_feature": [0, 5], "threshold": [1.5, -0.2], "default_left": [1, 0],
                  "left_child": [1, -1], "right_child": [-2, -3],
                  "leaf_value": [0.01, -0.02, 0.03]}, … ]}}
}
```

- `feature_set`（目前是 `sg-v1`）與 `feature_params`：特徵集的名稱，以及訓練時用的視窗與各行為特徵的訓練尺度（`spec`：`baseline_days`、`min_baseline_days`、`behavior_days`、`min_behavior_days`；`behavior_scales`：步數、睡眠、壓力各一個）。雲端用 `risk/features.py` 的 `feature_builder` 依這兩個欄位建出同一組特徵。
- `groups`：解釋用的因子群組，鍵是固定的識別碼（儀表板自己對應中文名稱），值是特徵名。群組必須互斥，且恰好涵蓋模型用到的所有特徵。
- `reference.rows`：最多 50 列來自 train 的特徵向量（固定種子抽樣），每列是特徵名到數值或 `null` 的對照。這是「全體平均分布」的背景。
- 樹（照 LightGBM 的 `dump_model` 壓縮成平行陣列）：
  - `split_feature` 是 `features` 的索引；`threshold` 的規則是 **`x <= threshold` 往左**；`default_left` 為 1 時，**缺值（`null`／NaN）往左**，否則往右。LightGBM 的 `missing_type` 為 `None` 的節點，匯出時要把缺值的方向預先算成 `0.0 <= threshold` 的結果；匯出遇到 `Zero` 型缺值或類別型分裂就拒絕。
  - `left_child`／`right_child`：`≥ 0` 是內部節點的索引，`< 0` 是葉：葉索引 `= −1 − 值`（即 `~值`）。根是節點 0；只有一片葉的樹寫成 `split_feature = []`、`leaf_value = [v]`，並讓評估器直接回傳這個值。
  - 第 `c` 類的原始分數是所有 `class == c` 的樹的葉值總和；機率是 20 類原始分數的 softmax。只匯出 `best_iteration` 內的樹。
- 匯出與評估的一致性要求：同一列特徵，雲端評估器的機率與 `booster.predict` 的差 `≤ 1e-9`。

## 模型引擎輸出（每位參與者、每個起點）

`DistributionForecaster.forecast(days, origin)` 回傳（`days` 是這位參與者的每日資料，個人對照的列由它自己算）：

| 欄位 | 內容 |
|---|---|
| `probabilities` | 20 個機率（和為 1） |
| `baseline_bpm`、`rhr_offset` | `b_t` 與 `ceil(b_t)` |
| `expected_rhr`、`p10_rhr`、`p90_rhr` | 見上 |
| `references` | `{"population": [20], "personal": [20] \| null}`：對照分布，即背景列上的平均預測 |
| `contributions` | `{"population": {群組: [20]}, "personal": {…} \| null}`：每個群組對每一類機率的 Shapley 貢獻（機率單位 0 到 1）；每一類的各群組貢獻加起來等於 `probabilities[i] − references[i]`（容差 1e-9） |
| `expected_reference` | `{"population": bpm, "personal": bpm \| null}`：對照分布的 RHR 期望值 |
| `expected_shift` | `{"population": {群組: bpm}, "personal": … \| null}`：每個群組把 RHR 期望值推了多少 bpm（= 貢獻向量與各類 bpm 的內積）；加總等於 `expected_rhr − expected_reference` |
| `personal_days` | 找到幾列可用的個人特徵列（最多 28）；一列都沒有時 `references.personal` 為 `null`，這個數字（0）仍會寫入 |
| `history_days`、`trained_history_days` | 這次預測依據的天數、模型訓練要求的天數（見[營運說明](risk-forecast.md#歷史很短時)） |

- **歸因**是對 7 個群組的精確 interventional Shapley 值（128 個聯盟）：聯盟 `S` 的值是「背景每一列，把 `S` 內群組的特徵換成這次預測的值，其餘保持背景值」所得的 20 類機率的平均。對 20 類向量值函數同時算。評估必須向量化（numpy）。
- **全體平均分布**的背景是模型檔的 `reference.rows`。**我自己最近的分布**（最多 28 天）的背景是這位參與者在起點之前最近 28 個日曆日內、每天用同一個特徵建構器算得出的特徵列（起點當天不含）；有幾列就用幾列，一列都沒有才不提供（`personal = null`）。列很少時（例如 1 到 2 列）它幾乎就是那一兩天的預測，「比平常高或低多少」會接近 0；`personal_days` 記錄用了幾列。
- 缺值：特徵 `None` 一律當 NaN 交給樹的預設方向。

## 資料表與視圖

遷移 `017_risk_distribution.sql`（`016` 之後）：

```sql
CREATE TABLE risk_distribution (
  source               TEXT NOT NULL,
  source_user_id       TEXT NOT NULL,
  origin_date          DATE NOT NULL,
  origin_start_time    TIMESTAMPTZ NOT NULL,
  origin_duration_s    INTEGER NOT NULL CHECK (origin_duration_s >= 0),
  baseline_bpm         DOUBLE PRECISION NOT NULL,
  rhr_offset           SMALLINT NOT NULL,
  probabilities        DOUBLE PRECISION[] NOT NULL CHECK (cardinality(probabilities) = 20),
  expected_rhr         DOUBLE PRECISION NOT NULL,
  p10_rhr              SMALLINT NOT NULL,
  p90_rhr              SMALLINT NOT NULL,
  "references"         JSONB NOT NULL,
  contributions        JSONB NOT NULL,
  expected_reference   JSONB NOT NULL,
  expected_shift       JSONB NOT NULL,
  personal_days        SMALLINT,
  features             JSONB NOT NULL DEFAULT '{}',
  model_id             TEXT NOT NULL,
  model_version        TEXT NOT NULL,
  feature_set          TEXT NOT NULL,
  history_days         SMALLINT CHECK (history_days >= 0),
  trained_history_days SMALLINT CHECK (trained_history_days > 0),
  generated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (source, source_user_id, origin_date, model_id)
);
```

- `risk_distribution_attributed`（security barrier）：歸屬規則：預測所據那一天的區間屬於哪位參與者（依 `origin_start_time`、`origin_duration_s` 與 `wearable_link`），和其他 wearable 歸屬視圖一樣，輸出除 `source`、`source_user_id`、`origin_start_time`、`origin_duration_s`、`features` 以外的所有欄位，加上 `participant_id`、`deployment_id`；`GRANT SELECT … TO telehealth_reader`。
- 參與者退出並選 `--delete-data` 時，`wearable_store.delete_users` 一併刪除這張表的列；寫入同樣要確認 `wearable_link` 裡還有該使用者。
- 同一個 `model_id` 重跑會覆蓋同一起點的列。

## Grafana「RHR 預測」頁

取代「每日脈絡」的首頁位置（uid `telehealth-insight` 與預設首頁設定不變），原本的表收進預設收合的列。畫面（上到下）：

1. 變數：參與者；預測日（這位參與者有預測的日子，選項直接寫被預測的日期，預設最新的一天；兩張卡、分布圖和因子推力都顯示選到的那一天；在熱圖上點一天也會選它）；對照分布（「我自己最近的分佈（最多 28 天）」／「全體平均分佈」，後者是 personal 為 null 時的備案，卡片上註明）。
2. 兩張卡：**平常 RHR**（對照分布的期望值）、**RHR 期望值**（預測日；比平常 ±x，P10–P90）。
3. 左：隔天 RHR 分布（預測是平滑的面積，平常是橘色粗線，橫軸是絕對 bpm，兩端標 `≤`、`≥`）；hover 某個 bpm顯示預測、平常、差與各因子貢獻的左右長條，數字單位一律 `%`。右：各因子把 RHR 期望值推了多少 bpm。
4. 下：最近 N 天的熱圖（縱軸絕對 RHR），疊上 RHR 期望值、P10／P90 與實際 RHR（一條線，還沒有實際值的日子沒有點）；每格是實心顏色，格子之間不畫線。欄是被預測的那天（`origin_date + 1`），標日期，不寫「今天」「明天」；選到的預測日用粗框圈起來，游標指到的那一天在 x 軸上標出日期。hover 一格顯示那天那格的因子貢獻。時間範圍只決定熱圖畫幾天，不影響上方。
5. 收合列：預測紀錄（每天的期望值、P10／P90、依據天數、產生時間）；背景（原「每日脈絡」的表）。

圖用 Business Charts（`volkovlabs-echarts-panel`，固定 7.3.0）畫，因為原生 Grafana 的 tooltip 不能畫長條，熱圖也不能疊線與點。圖的 JavaScript 寫在儀表板 JSON 裡；映像在建置時安裝外掛。

## 與排程和部署的關係

排程、模型檔放在 S3、任務角色與隱私依據在 [risk-forecast.md](risk-forecast.md)；那裡的 `wearable predict` 指令、表與模型檔格式就是這份文件定義的。
