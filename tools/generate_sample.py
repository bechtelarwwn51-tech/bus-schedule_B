"""產生示範用的假資料（不是真實運量）

執行：.venv\\Scripts\\python tools\\generate_sample.py
輸出：sample_data\\route_R001.json、records_R001.csv、route_R002.json、records_R002.csv

模擬方式：
- 每站每小時的上車需求 = 站點基本量 × 時段曲線 × 日期類型倍率 × 每週成長
- 每位乘客依各站吸引力，隨機選一個後面的站下車，所以車上人數一定合理
- 發車時刻用「現行班表」：尖峰 8 分、一般 12～15 分、晚上 20 分
"""
import csv
import json
import math
import random
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "sample_data"
TW = timezone(timedelta(hours=8))
FIRST_DAY = date(2026, 9, 4)
DAYS = 56                                          # 8 週

# 時段曲線（0～1），以「小時」為單位，中間用線性內插
CURVES = {
    "commute": {5: .25, 6: .55, 7: 1.0, 8: .95, 9: .55, 10: .35, 12: .4, 14: .35, 16: .55, 17: .9, 18: 1.0, 19: .65, 21: .3, 23: .12},
    "school":  {5: .05, 6: .25, 7: .85, 8: 1.0, 9: .45, 10: .35, 12: .55, 13: .4, 15: .45, 16: .85, 17: 1.0, 18: .55, 20: .25, 23: .05},
    "leisure": {5: .02, 7: .1, 8: .25, 9: .55, 10: .9, 11: 1.0, 13: .85, 14: 1.0, 15: .9, 16: .75, 17: .55, 18: .3, 20: .12, 23: .03},
    "market":  {5: .3, 6: .7, 7: .9, 8: 1.0, 9: .9, 10: .75, 11: .6, 12: .45, 14: .3, 16: .4, 17: .5, 19: .3, 21: .15, 23: .05},
}
DAY_MULT = {  # 平日、週六、週日
    "commute": (1.0, .45, .35), "school": (1.0, .2, .12),
    "leisure": (1.0, 2.6, 2.9), "market": (1.0, 1.25, 1.1),
}

ROUTES = [
    {
        "route_id": "R001", "route_name": "試辦 A 線", "direction": "去程",
        "params": {"seat_capacity": 60, "fleet_size": 14, "one_way_minutes": 45, "layover_minutes": 10,
                   "target_load_factor": 0.8, "max_headway_minutes": 30},
        "growth": 0.01,
        # 站名, 上車基本量（人/小時）, 類型, 下車吸引力
        "stops": [
            ("景美捷運站", 170, "commute", 1), ("景美市場", 65, "market", 2), ("試院", 45, "commute", 2),
            ("辛亥捷運站", 100, "commute", 5), ("萬芳醫院", 60, "commute", 4), ("萬芳社區", 90, "commute", 3),
            ("木柵國小", 35, "school", 3), ("政治大學", 0, "school", 9),
        ],
    },
    {
        "route_id": "R002", "route_name": "試辦 B 線", "direction": "去程",
        "params": {"seat_capacity": 60, "fleet_size": 7, "one_way_minutes": 25, "layover_minutes": 8,
                   "target_load_factor": 0.8, "max_headway_minutes": 30},
        "growth": 0.0,
        "stops": [
            ("木柵捷運站", 90, "leisure", 1), ("木柵市場", 45, "market", 2), ("興隆路口", 30, "commute", 2),
            ("政大二街", 25, "school", 2), ("指南路口", 20, "leisure", 2), ("動物園", 0, "leisure", 8),
        ],
    },
]


def curve(kind: str, minute: float) -> float:
    pts = sorted(CURVES[kind].items())
    h = minute / 60
    for (h0, v0), (h1, v1) in zip(pts, pts[1:]):
        if h0 <= h <= h1:
            return v0 + (v1 - v0) * (h - h0) / (h1 - h0)
    return pts[-1][1]


def poisson(lam: float) -> int:
    if lam <= 0:
        return 0
    if lam > 30:
        return max(0, round(random.gauss(lam, math.sqrt(lam))))
    k, p, limit = 0, 1.0, math.exp(-lam)
    while True:
        p *= random.random()
        if p <= limit:
            return k
        k += 1


def current_headway(minute: int, day_idx: int) -> int:
    """現行班表（固定、沒有依需求調整）"""
    if day_idx > 0:                       # 週末
        return 20 if minute < 9 * 60 or minute >= 20 * 60 else 15
    if 7 * 60 <= minute < 9 * 60 or 17 * 60 <= minute < 19 * 60:
        return 8          # 尖峰
    if minute < 7 * 60 or 19 * 60 <= minute < 21 * 60:
        return 12         # 尖峰前後
    if minute >= 21 * 60:
        return 20         # 晚間
    return 15             # 白天離峰


def generate(route: dict) -> list[list]:
    stops = route["stops"]
    n = len(stops)
    one_way = route["params"]["one_way_minutes"]
    rows = []
    for d in range(DAYS):
        day = FIRST_DAY + timedelta(days=d)
        day_idx = {5: 1, 6: 2}.get(day.weekday(), 0)
        weekday_noise = random.uniform(0.9, 1.1)
        growth = 1 + route["growth"] * (d / 7)
        t = 5 * 60 + 30
        while t < 23 * 60:
            hw = current_headway(t, day_idx)
            trip_id = f"T{t // 60:02d}{t % 60:02d}"
            congestion = 1.15 if (7 * 60 <= t < 9 * 60 or 17 * 60 <= t < 19 * 60) and day_idx == 0 else 1.0
            onboard_dest = [0] * (n + 1)
            for i, (name, base, kind, _) in enumerate(stops, start=1):
                arrive = t + one_way * congestion * (i - 1) / (n - 1)
                alight = onboard_dest[i]
                onboard_dest[i] = 0
                lam = base * curve(kind, arrive) * DAY_MULT[kind][day_idx] * growth * weekday_noise * hw / 60
                board = poisson(lam) if i < n else 0
                later = [(j, stops[j - 1][3]) for j in range(i + 1, n + 1)]
                if later:
                    total_w = sum(w for _, w in later)
                    for _ in range(board):
                        r, acc = random.random() * total_w, 0
                        for j, w in later:
                            acc += w
                            if r <= acc:
                                onboard_dest[j] += 1
                                break
                ts = datetime.combine(day, datetime.min.time(), TW) + timedelta(minutes=arrive)
                ts += timedelta(seconds=random.randint(0, 50))
                rows.append([route["route_id"], route["direction"], day.isoformat(), trip_id, i, f"S{i:02d}",
                             ts.isoformat(timespec="seconds"), board, alight, "auto"])
            t += hw
    return rows


def main():
    random.seed(20261030)
    OUT.mkdir(exist_ok=True)
    for route in ROUTES:
        route_json = {
            "schema_version": "1.0",
            "route_id": route["route_id"], "route_name": route["route_name"], "direction": route["direction"],
            "stops": [{"seq": i, "stop_id": f"S{i:02d}", "stop_name": s[0]} for i, s in enumerate(route["stops"], start=1)],
            "params": route["params"],
        }
        (OUT / f"route_{route['route_id']}.json").write_text(
            json.dumps(route_json, ensure_ascii=False, indent=2), encoding="utf-8")
        rows = generate(route)
        with open(OUT / f"records_{route['route_id']}.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["route_id", "direction", "service_date", "trip_id", "stop_seq", "stop_id",
                        "arrival_time", "boarding", "alighting", "source"])
            w.writerows(rows)
        print(f"{route['route_id']}：{len(rows):,} 筆紀錄")


if __name__ == "__main__":
    main()
