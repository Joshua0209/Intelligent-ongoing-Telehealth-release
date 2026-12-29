# README 用圖

根目錄 [README](../../README.md) 的圖，由 [`build.py`](build.py) 從期末報告的素材產生。只做裁切、縮放與排版，曲線與數字沒有改動。

```bash
python3 docs/report/package.py     # 先產生報告的單張圖（docs/report/dist/ 裡的 ZIP）
python3 docs/images/build.py       # 需要 Pillow 與 pdftoppm（Poppler）
```

| 檔案 | 內容 | 來源 | 性質 |
|---|---|---|---|
| `hero.jpg` | 實機照片、「自由比較」與「RHR 預測」並排 | [`photo-devices.jpg`](../report/figures/photo-devices.jpg)、[`captures/`](../report/figures/captures/) 的兩張網站截圖 | 實測 |
| `hardware.jpg` | 兩組實機，加上零件標籤 | 報告圖 3 | 實測，2026-12-15 拍攝 |
| `compare.png` | 「自由比較」一整天，加上曲線標籤 | 報告圖 7 | 實測，2026-12-22 |
| `pages.png` | 其他四個頁面的面板 | 報告圖 11 | 實測，2026-12-17 至 12-24 |
| `timeline.png` | 兩組裝置在正式環境的狀態 | 報告圖 9 | 實測，2026-12-13 至 12-24 |

架構圖與「RHR 預測」截圖直接用[報告的檔案](../report/figures/)。手錶資料屬於作者本人，本人同意展示；拍攝工具與授權見[報告的素材清單](../report/MANIFEST.md)。
