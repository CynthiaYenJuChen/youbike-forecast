# youbike-forecast

[English](README.md) | **中文**

預測 YouBike 站（台北市＋新北市）一小時後會有幾台車，並說明是哪些因素在影響。

**即時地圖：[中文](https://cynthiayenjuchen.github.io/youbike-forecast/?lang=zh) | [English](https://cynthiayenjuchen.github.io/youbike-forecast/?lang=en)**，每 15 分鐘更新一次。

```
YouBike + 天氣 API  ->  collector.py      每 15 分鐘在 GitHub Actions 執行，存進 data/
                    ->  build_dataset.py  清理、特徵、60 分鐘後的目標值（Parquet）
                    ->  baseline.py       要打敗的基準分數，不用機器學習
                    ->  model.py          梯度提升樹，用同一份測試資料評分
                    ->  forecast.py       最新資料 -> 預測 -> 發布到 GitHub Pages 地圖
```

**目前狀態（2026-12-13 20:37 執行）：** 整條管線全自動運作：每 15 分鐘收集約 3,400 個站，接著預測並更新到地圖。從 2026-12-09 晚上起資料沒有中斷。模型比基準好約 3%（平均誤差 2.72 台，基準是 2.80 台），能提前抓到 24% 快沒車的站，目前資料還不到五天；詳見[成績](#成績)。

## 快速開始

```bash
git pull                                                  # 取得最新收集的資料
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python build_dataset.py                         # data/ -> data/processed/dataset.parquet
.venv/bin/python baseline.py
.venv/bin/python model.py
```

`git pull` 不會更新資料集，pull 之後要再跑一次 `build_dataset.py`。這一步會**覆蓋** `dataset.parquet` 和 `build_report.json`，想比較不同版本的話要先複製一份。`data/processed/` 裡的東西都不會 commit。

`baseline.py` 和 `model.py` 都接受 `--data <parquet>` 和 `--test-frac`（預設 0.3）。每次執行的分數會另存成新的 `baseline_<時間>.json` / `model_<時間>.json`，放在資料集旁邊。

## 資料收集

`collector.py` 每 15 分鐘在 GitHub Actions 上執行（`.github/workflows/collect.yml`），並把結果 commit 進來：

- 主要觸發：cron-job.org 每 15 分鐘呼叫 `workflow_dispatch` API，用的是只有這個 repo 的 Actions 讀寫權限的細粒度 token。GitHub 內建的 `schedule` 太常延遲或跳過，不能依賴（實際觀察過每 5–9 小時才跑一次）。
- 收集不再用 GitHub 的 `schedule`：它偶爾跑的那幾次時間對不上 15 分鐘格子，清洗時本來就會被丟掉。萬一外部觸發停了（例如 token 過期），下面的健康檢查會發現。

| 路徑 | 內容 |
|---|---|
| `data/snapshots/<日期>/<時間>_bikes.csv.gz` | 雙北所有站，一站一列：`city, sno, act, total, rent, return, yb2, eyb, mday`（每次約 24 KB） |
| `data/stations.csv` | 站點資訊（名稱、地址、`lat`/`lng`、`first_seen`）；只在有新站或資料變動時才改寫 |
| `data/raw/<日期>/<時間>_weather.json.gz` | Open-Meteo 在 10 個點的目前天氣與未來 3 小時預報，原始資料（約 1 KB） |
| `data/logs/<日期>.jsonl` | 每次執行一行：哪些來源成功、筆數、錯誤、各來源的 `fetched_at` |

快照欄位：`rent` = 可借車數，`return` = 可還空位，`total` = 總車位，`act` = 1 代表站點營運中，`mday` = 營運單位最後更新該站的時間（`YYYY-MM-DD HH:MM:SS`，台北時間）。`yb2`/`eyb`（一般車／電輔車）只有新北的資料有，台北是空的。快照用 `(city, sno)` 和 `stations.csv` 對應。

2026-12-07 以前存的是完整原始回應，檔名是 `data/raw/<日期>/<時間>_{taipei,new_taipei}.json.gz`；這些檔案都保留著。

健康檢查：`health_check.py` 讀取 `data/logs/` 最近 6 小時的紀錄，以下任一情況就判定失敗：最新一次執行超過 45 分鐘前、實際執行次數不到應有的 70%、兩次執行間隔超過 60 分鐘、某個來源成功率低於 90%，或某個城市的站數突然少了 10%。`.github/workflows/health.yml` 每 3 小時執行一次（由 cron-job.org 觸發，GitHub `schedule` 備援）；失敗時那次執行會變紅燈，GitHub 會寄信通知 repo 擁有者。之所以需要它，是因為收集程式的綠燈看不出「根本沒跑」的那幾次：第一週每次執行都成功，但總共只跑了 15 次。在本機執行：`python3 health_check.py [--hours 6] [--interval 15]`。

錯誤處理：每個請求最多重試 3 次，間隔逐次拉長；一個來源失敗不會影響其他來源；新北只拿到部分資料時會保留，並在該次紀錄標記 `"ok": false`；就算收集失敗，執行紀錄還是會 commit；兩次執行不會重疊。

## 地圖

`.github/workflows/deploy.yml` 在每次收集成功後執行（程式或網頁有改動並 push 時也會執行）：

1. `forecast.py` 重建資料集，預測每個站 60 分鐘後的狀況。模型每天重新訓練一次，中間都用快取。
2. 結果寫進 `site/forecast.json`（不 commit）。
3. `site/` 是用 Leaflet 做的靜態網頁，部署到 GitHub Pages，不需要伺服器。

地圖功能：切換「現在」和「一小時後」、「借車」和「還車」；用中文或英文搜尋站名；點站點可以看數字、可能沒車的提醒，以及附近比較有車的站。每個站依車數上色；資料超過 40 分鐘沒更新時，頂部會變紅。

空位的預測由車數預測推算：被借走一台車，就多出一個空位。

在本機執行：

```bash
.venv/bin/python forecast.py
.venv/bin/python -m http.server 8000 -d site     # http://localhost:8000
```

## 資料集

`build_dataset.py` 隨時可以從 `data/` 重建資料集。產出：`data/processed/dataset.parquet`，以及 `data/processed/build_report.json`，記錄每條清理規則刪掉幾筆。

**一列 = 某個站在某個 15 分鐘時段的狀況。** 除了目標值之外，每個欄位都是那個時段當下就已經知道的資訊，所以未來的資料不會洩漏進特徵。

清理規則，依序：

1. 刪除沒有營運的站（`act != 1`）。
2. 刪除缺數字或不合理的資料：`total <= 0`、負數、`rent > total`，或 `rent + return > total`。（`rent + return < total` 保留：那是維修中的車位或車。）
3. 刪除過時的回報：站點自己的更新時間（`mday`）比抓取時間晚超過 60 分鐘，或比抓取時間早超過 5 分鐘。
4. 把每次執行對齊到最近的 15 分鐘整點，離整點超過 5 分鐘的就刪掉。兩次執行落在同一個時段時，留比較接近整點的那次。
5. 過去的車數和目標值只用完全相同的時段去查。查不到就留空值，絕不拿隔壁時段代替。

2026-12-07 以前的原始 JSON 不會讀進來：那時每次執行相隔 5–15 小時，沒有任何一筆找得到 60 分鐘前或後的資料可以配對。

| 欄位 | 意思 |
|---|---|
| `slot` | 15 分鐘時段（台北時間）；`run_at` = 實際開始執行的時間 |
| `station_id` | `city:sno`；`name`、`area`、`lat`、`lng` 來自 `stations.csv` |
| `total`, `rent`, `return` | 該時段的總車位、可借車數、可還空位 |
| `yb2`, `eyb` | 一般車／電輔車（只有新北） |
| `fill` | `rent / total`，站點有多滿 |
| `report_age_min` | 站點最後更新到抓取之間隔了幾分鐘 |
| `rent_lag15/30/60` | 15/30/60 分鐘前的 `rent`；`delta60 = rent - rent_lag60` |
| `nb_count`, `nb_fill`, `nb_delta60` | 500 公尺內的鄰近站：有幾個站、合起來有多滿、過去 60 分鐘平均變了幾台 |
| `hour`, `time_of_day`, `weekday`（0 = 週一） | 時間特徵 |
| `is_holiday`, `is_offday` | 台灣國定假日；週末或假日 |
| `weather_point` | 最近的 Open-Meteo 網格點（見[限制](#限制)） |
| `temp_now`, `humidity_now`, `precip_now`, `weather_code_now`, `wind_now` | 抓取當下的天氣 |
| `precip_fc`, `precip_prob_fc`, `temp_fc` | **抓取當下發布的**預報，對應目標時間所在的那個小時 |
| `rent_t60` | **目標值**：60 分鐘後的 `rent`；`return_t60` 同理 |
| `empty_t60`, `full_t60` | 目標時間站點沒車（`rent_t60 = 0`）／沒位（`return_t60 = 0`） |
| `has_target` | 只用這欄為 true 的列來訓練；其他列仍可用於即時預測 |

## 成績

依時間切分，絕不隨機切：最新的 30% 時段當測試，測試前最後 60 分鐘不拿來訓練，因為它們的目標值落在測試期間內。樹的棵數和提醒門檻，都是用訓練期間的最後四分之一來挑，不用測試資料。

2026-12-13 20:37 的執行：訓練期間 12-09 20:00 – 12-12 13:45（設定用它的最後四分之一 12-11 21:30 – 12-12 13:45 來挑），測試期間是週末 12-12 15:00 – 12-13 19:30（393,645 筆）。挑出的設定：車數模型 400 棵樹（到上限）、沒車 263 棵、沒位 102 棵；機率達 18%（沒車）或 17%（沒位）就提醒。

**60 分鐘後有幾台車**

| | 平均誤差（MAE） | RMSE | 誤差 2 台以內 |
|---|---|---|---|
| 照抄現在（persistence） | 2.80 | 4.62 | 63.2% |
| 照過去一小時趨勢（trend） | 3.65 | 5.80 | 54.0% |
| 站點平均（station mean） | 5.81 | 8.25 | 30.9% |
| **模型** | **2.72** | **4.48** | **64.3%** |

**60 分鐘後會不會沒車／沒位**

| | 準確率（提醒時真的發生） | 召回率（發生時有提醒到） | 召回率，只算新發生的 |
|---|---|---|---|
| 沒車：照抄現在 | 38.6% | 38.3% | 0% |
| 沒車：照過去一小時趨勢 | 20.4% | 59.3% | 34.1% |
| 沒車：**模型** | 32.3% | 52.0% | 24.2% |
| 沒位：照抄現在 | 45.6% | 44.9% | 0% |
| 沒位：照過去一小時趨勢 | 20.4% | 58.3% | 32.1% |
| 沒位：**模型** | 46.0% | 51.6% | 17.8% |

「新發生的」是指現在還正常、一小時內才變成沒車或沒位的站，這些才是值得提醒的。趨勢法抓到的比較多，但誤報也多很多。模型的沒車提醒約每 3 次 1 次正確，比照抄現在低，因為門檻用 F1 挑，偏向多抓一些；多數新發生的情況還是抓不到，所以地圖上的提醒只當作參考，並註明它實際有多準。依小時來看，半夜模型跟照抄現在一樣，只有 6 點到 20 點車流大時才比較好。

模型用的是 scikit-learn 的 `HistGradientBoosting`：一個迴歸模型預測未來一小時車數的變化，另外各一個分類模型判斷會不會沒車、會不會沒位。依 permutation importance，影響車數最大的因素依序是：時間、現在的車數、站點有多滿、15 分鐘前的車數。

## 限制

- **資料不到五天，模型只看過一個週末早上的資料。** 訓練大多是平日，測試是週末，所以分數會隨資料累積而變動，測試期間不同的執行結果也不能直接比較。
- **天氣和星期幾在資料集裡，但沒放進模型。** 只有這幾天的資料時，這些欄位多半只是在告訴模型「今天是哪一天」；加入天氣後驗證誤差反而變大（2.14 台 vs 2.11 台，12-11 的執行）。
- **天氣資料比看起來粗。** Open-Meteo 把要求的 10 個點對應到只有 5 個不同的網格。
- **英文地圖上有些文字還是中文**：底圖的街道名稱，以及少數原始資料沒有英文名稱的站。

## 下一步

1. 等累積約三週資料（約 12-30），包含幾個週末和元旦假期後，重新訓練。
2. 加入「昨天同一時間的變化」，這是目前最有希望的特徵（和實際變化的相關係數 0.30，過去一小時變化只有 -0.08）。
3. 再試一次天氣和星期幾，測試成績有變好才保留。
