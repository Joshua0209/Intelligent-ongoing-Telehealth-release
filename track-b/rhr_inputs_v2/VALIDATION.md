# Validation record

## 合成測試（不讀 `IOT/`）

```bash
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 PYTHONPATH=track-b \
  python -m unittest discover -s track-b/rhr_inputs_v2 -t track-b -p 'test_*.py' -v
```

結果：**43 個測試通過**（本機 Python 3.12／pandas 3.0.6／scipy 1.17；Terra Python 3.13／pandas 3.0.3）。`uvx ruff@0.14.10 check` 通過，`tools/ci/check_paths.py --all` 通過。

覆蓋範圍：

- **與 Wave 5 的一致性**：`extended_panel` 與 `build_panel` 的列、key 與每個 Wave 5 欄位逐格相等（`assert_wave5_equal`）；`require_label=False` 只多出標籤未知的起點、其餘特徵不變；單一測站規則與靜態共變數連結。
- **洩漏**：把 `t` 之後所有 Garmin 與空氣資料乘上隨機倍數，`t` 及更早起點的所有特徵不變（`eo_*` 只在起點 `t` 本身改變）；`daily_channels` 同樣不看未來；Gp 尺度、`g_*` 尺度、環境尺度與熱／冷門檻在 train 期之後的改動下不變、在 train 期內的改動下會變。
- **X（族群訊號）**：留一法排除自己（改變自己的 `dev0` 不影響自己的訊號、會影響別人）；其他人少於 5 位（同測站少於 3 位）為 NaN；`dev0` 未知者不計入；t−2..t 平均。
- **V（動態）**：手算序列驗證距上次高值天數（含上限 90 與「從未」）、連續長度、斜率（有效日不足為 NaN）、缺失日數、SD。
- **C（日曆）**：t 與 t+1 的節日、補班日、春節距離夾限、颱風日、t+1 年內日編碼；颱風清單不可用時不產生該欄。
- **E／安慰劑**：氣候異常與 `rhr_common.air.anomalies` 逐格相等（4 個 v1 頻道）；區塊均值等於 Wave 5 `cx_` 欄；氣溫降幅、日溫差、熱事件連續長度依定義；體感溫度參考值；雨量 `log1p`；零 IQR 頻道被移除；安慰劑特徵恰為真特徵往前 `m` 天（`m` 為 7 的倍數）。
- **準備程式**：v1 欄位與 `clean_garmin` 逐格相等；非正心率、負計數與負時長為 NaN、睡眠缺失時分期為 NaN；就寢時刻的 UTC→在地 12–36 尺度；個人異常與 `personal_anomalies` 相同算法；空氣有效規則（18 小時、極值、測站過濾、地理版本旗標、雨量 `NR` 編碼）。
- **靜態連結**：匯出欄位恰為白名單且全為數值、文字欄位不外洩、跨列變動與模糊 ID 計數、二元欄位檢查。
- **v1 等同守衛**：數值不符、一邊已知一邊未知、缺列都會觸發 `V1Mismatch`；v2 多出的空氣列允許。
- **揭露與生命週期**：gate 報告不含參與者 ID、小於 10 人的靜態覆蓋格被遮蔽；`prepare` exclusive 寫入、檔案權限 0600、不覆寫既有 run、輸出必須在 `.private/` 內、失敗只記錄例外型別。

## 授權環境執行紀錄（Terra）

- `gate-001`：`complete`；counts only。v1 等同檢查通過、Wave 5 面板等同斷言通過、測試窗 Wave 6 key 計數（K=3：14,782／1,762；K=5：16,429／660）完全相符。**發現**：2014–2017 年雨量的無降雨小時以特殊值（`NR`）編碼，只用 `rainfall_sum_24h` 會讓基準期雨量幾乎全缺。依 PROTOCOL §3 的規則改為把 `NR` 視為已知的 0 mm 小時（gate 強制的唯一修改）。
- `gate-002`：`complete`；同樣的檢查與計數，雨量缺值率降到與其他頻道相近的水準。
- `v2-001`：`complete`（`prepare`，凍結後唯一一次執行；約 1.5 分鐘）。重新載入寫出的 v2 檔後：v1 欄位與 v1 檔逐格相等（Garmin 0 差異、空氣最大絕對差在容許內）、`extended_panel` 與 Wave 5 `build_panel`（以 v1 檔建立）的 key 與全部 Wave 5 欄位逐格相等、Wave 6 key 計數相符；`manifest.json` 記錄輸出檔 SHA-256、`mapping.csv` 路徑與 SHA-256。
- 計數、缺值率與連結數字留在 `.private/`，未經揭露審查不得移入追蹤目錄。Terra 的 Git checkout 是舊結構，程式與 protocol 的實際版本以 `run.json` 的 `source_sha256` 為準。

## 限制

- 2022 年起的測站對應假設居住地不變（未驗證）；測試窗已被先前波次看過。
- 靜態問卷欄位在人員內無變動（單次調查），不代表之後的狀態；寬表中有靜態記錄的人數少於 Garmin 的人數，沒有靜態記錄者 `z_*` 為 NaN。
- 雨量在已知小時為 18–23 的日子是下界。
- 靜態欄位雖為人內常數，尚未核實每項量測／問卷的取得時間是否早於每個預測起點；因此 `Z` 的預測比較只作探索，不足以支持可部署的增益。時間戳未核實前不得將其當成已知的線上輸入。
- `X` 及次日颱風停班資訊以回溯日結束為可得時間；未逐筆核實實際同步／公告時間，部署前須另驗證。

## 整合資料品質審查（2026-12-20）

另以授權的環境資料診斷程式執行 `rainfall-001`：在原準備流程的測站範圍，將 2014–2024 年逐小時雨量的 `NR` 數與逐日 `n_special` 按測站日期核對，確認一致；支持本版把雨量特殊小時視為無降雨的來源假設。這不是對其他測項特殊碼的通用規則，亦不改變既有輸入與結果。審查輸出留在 Terra 的 `.private/audits/`。

`sleep-time-001` 另核對 Garmin 睡眠起始 Unix timestamp（轉台北時間）加總睡眠時長，確認有合法時間戳與時長的紀錄均在該列 origin 日結束前完成，未發現因整夜跨日而把隔日睡眠放入當日的情形。這只驗證來源日期對齊，不證明實際 API 到達時間；不改變任何模型或評估鍵。審查與來源雜湊同樣留在 Terra 的 `.private/audits/`。
