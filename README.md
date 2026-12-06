# 公車週期性排班推薦系統

路線固定，依每一站、每個時段的上下車人數（或臺北市公車即時車上人數 `RemainingNum`）預測乘客量，算出各時段的最佳班距，產生平日、週六、週日每週循環使用的班表。

## 啟動（本機）

雙擊 `start.bat`，瀏覽器會自動打開 http://localhost:8000 。
第一次執行會自動建立 `.venv` 並安裝套件。要關閉時，在黑色視窗按 `Ctrl+C`。

- API 說明頁：http://localhost:8000/docs
- VS Code：按 F5 也能啟動（可以設中斷點）
- 圖表套件 ECharts 從網路載入，使用時電腦要連網

## 兩種資料來源

1. **自動蒐集真實臺北市公車**：點「＋ 新增路線」→ 搜尋路線（如 `羅斯福路幹線`、`棕6`、`307`）→ 帶入去程／返程並勾選「建立後開啟背景自動蒐集」。系統每 20 秒從臺北市公運處 `BusSeatEvent.gz` 追蹤線上車輛離站人數，完跑後自動補齊過站不停站點並寫入資料庫。
2. **範例資料或手動 CSV**：路線列表按「載入範例資料」可建立 `R001`、`R002` 兩條 8 週示範路線；也可在「資料」分頁上傳 `records.csv`。

## 部署到 Render ＋ Turso（免費雲端 24 小時自動蒐集）

1. **建立免費 Turso 雲端資料庫**（https://turso.tech/ ）：
   - 建立一個 Database，取得 `libsql://...turso.io` 網址與 Auth Token。
2. **部署到 Render**（https://render.com/ ）：
   - 將專案推上 GitHub，在 Render 選 **New + → Blueprint**（或 Web Service）連結倉庫，會自動讀取 `render.yaml`（新加坡機房）。
   - 填入三個環境變數：
     - `TURSO_DATABASE_URL`：Turso 資料庫網址
     - `TURSO_AUTH_TOKEN`：Turso 金鑰
     - `ADMIN_PASSWORD`：自訂管理員密碼（開啟管理保護鎖，查詢瀏覽免密碼，新增／刪除路線與核定班表需先在網頁右上角解鎖）
3. **設定免費定時喚醒（防止 Render 閒置 15 分鐘休眠）**：
   - 到 https://cron-job.org/ 建立排程，每 10 分鐘呼叫 `https://<你的網址>.onrender.com/api/health`（建議設定台灣時間 `05:00`～`00:40` 營運時段執行，半夜收班自動休眠省額度）。

## 專案結構（對應 DFD）

```
backend/
  main.py        API、背景蒐集排程與網頁伺服器
  auth.py        輕量管理保護鎖（ADMIN_PASSWORD）
  taipei_bus.py  臺北市公車路線匯入（GetRoute/GetStop）與即時車上人數蒐集（BusSeatEvent）
  repo.py        1.0 管理路線
  importer.py    2.0 匯入與檢查上下車紀錄
  forecast.py    3.0 預測各站各時段人數
  schedule.py    4.0 計算最佳排班區間、5.0 產生週期班表
  db.py          資料表 D1～D4、蒐集設定表，支援本機 SQLite 與雲端 Turso 雙模式
  models.py      route.json 格式
  timeslots.py   時段（05:00～隔天 01:00，每 15 分鐘）與日期類型
  demo.py        載入範例資料
frontend/        網頁（HTML、CSS、JavaScript、ECharts）
sample_data/     範例路線與假資料
tools/generate_sample.py   重新產生假資料
render.yaml      Render 雲端部署設定檔
```

## 計算方式

- **預測**：同一日期類型、同一時段，取最近的資料（平日 20 天、週六日各 6 天），加權平均（越近越重）與線性趨勢各占一半；預測區間約 80%。
- **最短班距** ＝（單程 × 2 ＋ 休息 × 2）÷ 可用車輛數
- **最長班距** ＝ min（60 × 每車人數 × 目標滿載率 ÷ 每小時尖峰載客量，最長班距上限）；尖峰載客量取預測區間上緣。
- **推薦班距**：區間內好記的值（5、6、8、10、12、15、20、30 分），相鄰時段最多差 2 倍；最短大於最長時標示「車輛不足」並算出要加幾輛車。
