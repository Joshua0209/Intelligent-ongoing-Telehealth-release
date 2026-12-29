# 架構圖的圖示

[`../architecture.py`](../architecture.py)、[`../iot_changes.py`](../iot_changes.py) 與 [`../slides.py`](../slides.py) 把這個資料夾的 SVG 直接嵌進架構圖（設定、上傳、查詢三張，四張遮罩圖與簡報的兩張），[`../slides_shared.py`](../slides_shared.py) 用在簡報其他頁，執行時不需要網路。檔名是「圖庫-名稱」，從 [Iconify](https://iconify.design/) 下載。

| 檔案 | 用在 | 圖庫與授權 |
|---|---|---|
| `logos-aws*.svg` | AWS 標誌與各 AWS 服務（ALB、API Gateway、CloudFront、CloudWatch、DynamoDB、Fargate、Lambda、RDS、S3） | [SVG Logos](https://github.com/gilbarbara/logos)，CC0。畫法是 AWS Architecture Icons 的樣式，AWS 與各服務名稱屬於 Amazon |
| `logos-grafana.svg`、`logos-raspberry-pi.svg` | Grafana、Raspberry Pi | SVG Logos，CC0。商標屬於各自的持有人 |
| `simple-icons-arduino.svg`、`-sqlite.svg`、`-timescale.svg` | Arduino、SQLite、TimescaleDB | [Simple Icons](https://simpleicons.org/)，CC0。單色，品牌色由腳本上色 |
| `qr-iotfinal2026.svg` | 簡報第 13 頁，內容是 `https://is.gd/iotfinal2026` | 用 [segno](https://pypi.org/project/segno/) 產生（容錯等級 Q），不是圖示庫的檔案 |
| `mdi-*.svg` | 筆電、手機、手錶、雲、感測器、帳號、鑰匙、USB、heartbeat、設定、分布圖、長條圖、天氣等；溫度計、光線、PM2.5、CO、麥克風、路由器、篩選、折線圖、鈴、時鐘、JSON 只用在[書面報告的子系統圖](../../report/figures/diagrams.py) | [Material Design Icons](https://pictogrammers.com/library/mdi/)，Apache-2.0。單色，由腳本上色 |

換圖示：把新的 SVG 放進來，在 `architecture.py` 的 `ICONS` 登記檔名與上色方式（`None` 保留原色，`"accent"` 用圖的藍色，十六進位字串是品牌色），再重新執行用到圖示的畫圖腳本（見 [presentation.md](../../presentation.md#書面報告素材簡報不放)）。
