"""預測各站各時段人數（DFD 3.0）

3.1 計算各站車上人數（匯入時已算好，存在 records.onboard）
3.2 依日期類型與 30 分鐘時段彙總
3.3 加權平均（越近權重越高）＋ 線性趨勢，各占一半
3.4 產生預測曲線圖的資料
"""
import json
import sqlite3
from collections import defaultdict
from datetime import date
from statistics import pstdev

from .repo import NotFound
from .timeslots import (
    DAY_END, DAY_START, DAY_TYPES, HISTORY_DAYS, SLOT_COUNT, SLOT_MIN,
    check_day_type, day_type_of, slot_labels,
)

Z80 = 1.28   # 約 80% 預測區間

_SLOT_SQL = f"""
    SELECT service_date, stop_seq, (m - {DAY_START}) / {SLOT_MIN} AS slot,
           SUM(boarding) AS boarding, SUM(alighting) AS alighting, SUM(onboard) AS onboard
    FROM (
        SELECT service_date, stop_seq, boarding, alighting, onboard,
               CAST(substr(arrival_time, 12, 2) AS INTEGER) * 60
             + CAST(substr(arrival_time, 15, 2) AS INTEGER) AS m
        FROM records WHERE route_id = ? {{extra}}
    )
    WHERE m >= {DAY_START} AND m < {DAY_END}
    GROUP BY service_date, stop_seq, slot
"""


def _dates_used(conn, route_id: str, day_type: str) -> list[str]:
    dates = [r[0] for r in conn.execute(
        "SELECT DISTINCT service_date FROM records WHERE route_id = ? ORDER BY service_date", (route_id,))]
    dates = [d for d in dates if day_type_of(date.fromisoformat(d)) == day_type]
    return dates[-HISTORY_DAYS[day_type]:]


def predict(ys: list[float]) -> tuple[float, float]:
    """回傳（預測值, 殘差標準差）"""
    n = len(ys)
    if n == 0:
        return 0.0, 0.0
    weights = range(1, n + 1)
    wavg = sum(w * y for w, y in zip(weights, ys)) / sum(weights)
    if n < 3:
        return max(0.0, wavg), (pstdev(ys) if n > 1 else 0.0)
    xs = range(n)
    mx, my = (n - 1) / 2, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    intercept = my - slope * mx
    projection = intercept + slope * n          # 推到下一個同類型日期
    residuals = [y - (intercept + slope * x) for x, y in zip(xs, ys)]
    return max(0.0, 0.5 * wavg + 0.5 * projection), pstdev(residuals)


def compute_forecast(conn: sqlite3.Connection, route_id: str, day_type: str) -> list[str]:
    """計算整條路線某日期類型的預測，存進 D3，回傳使用的日期"""
    check_day_type(day_type)
    seqs = [r[0] for r in conn.execute("SELECT seq FROM stops WHERE route_id = ? ORDER BY seq", (route_id,))]
    if not seqs:
        raise NotFound(f"找不到路線 {route_id}")
    dates = _dates_used(conn, route_id, day_type)

    agg: dict[tuple[int, int], dict[str, dict[str, float]]] = defaultdict(dict)
    if dates:
        marks = ",".join("?" * len(dates))
        sql = _SLOT_SQL.format(extra=f"AND service_date IN ({marks})")
        for r in conn.execute(sql, (route_id, *dates)):
            agg[(r["stop_seq"], r["slot"])][r["service_date"]] = {
                "boarding": r["boarding"], "alighting": r["alighting"], "onboard": r["onboard"]}

    out = []
    for seq in seqs:
        for slot in range(SLOT_COUNT):
            cell = agg.get((seq, slot), {})
            series = {k: [cell.get(d, {}).get(k, 0) for d in dates] for k in ("boarding", "alighting", "onboard")}
            b, b_sd = predict(series["boarding"])
            a, _ = predict(series["alighting"])
            o, o_sd = predict(series["onboard"])
            out.append((route_id, day_type, seq, slot, round(b, 2), round(max(0.0, b - Z80 * b_sd), 2),
                        round(b + Z80 * b_sd, 2), round(a, 2), round(o, 2), round(o + Z80 * o_sd, 2)))

    conn.execute("DELETE FROM forecasts WHERE route_id = ? AND day_type = ?", (route_id, day_type))
    conn.executemany("INSERT INTO forecasts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", out)
    conn.execute("INSERT OR REPLACE INTO forecast_meta (route_id, day_type, dates_used) VALUES (?, ?, ?)",
                 (route_id, day_type, json.dumps(dates)))
    return dates


def ensure_forecast(conn, route_id: str, day_type: str) -> list[str]:
    meta = conn.execute("SELECT dates_used FROM forecast_meta WHERE route_id = ? AND day_type = ?",
                        (route_id, day_type)).fetchone()
    if meta is None:
        return compute_forecast(conn, route_id, day_type)
    return json.loads(meta["dates_used"])


def load_forecast(conn, route_id: str, day_type: str) -> dict[int, list[sqlite3.Row]]:
    """回傳 {站序: [各時段的預測列]}"""
    ensure_forecast(conn, route_id, day_type)
    by_stop: dict[int, list] = defaultdict(list)
    for r in conn.execute("SELECT * FROM forecasts WHERE route_id = ? AND day_type = ? ORDER BY stop_seq, slot",
                          (route_id, day_type)):
        by_stop[r["stop_seq"]].append(r)
    return by_stop


def route_curves(conn: sqlite3.Connection, route_id: str, day_type: str) -> dict:
    """整條路線每一站的預測曲線（給「排班對照」畫面用）"""
    check_day_type(day_type)
    stops = conn.execute("SELECT seq, stop_name FROM stops WHERE route_id = ? ORDER BY seq", (route_id,)).fetchall()
    if not stops:
        raise NotFound(f"找不到路線 {route_id}")
    dates = ensure_forecast(conn, route_id, day_type)
    fc = load_forecast(conn, route_id, day_type)
    return {
        "slots": slot_labels(),
        "dates_used": dates,
        "stops": [{
            "seq": s["seq"], "stop_name": s["stop_name"],
            "boarding": [r["boarding"] for r in fc[s["seq"]]],
            "alighting": [r["alighting"] for r in fc[s["seq"]]],
            "onboard": [r["onboard"] for r in fc[s["seq"]]],
            "onboard_hi": [r["onboard_hi"] for r in fc[s["seq"]]],
        } for s in stops],
    }


def stop_curve(conn: sqlite3.Connection, route_id: str, stop_seq: int, day_type: str) -> dict:
    """單一站點的預測曲線（給前端畫圖）"""
    check_day_type(day_type)
    stop = conn.execute("SELECT stop_id, stop_name FROM stops WHERE route_id = ? AND seq = ?",
                        (route_id, stop_seq)).fetchone()
    if stop is None:
        raise NotFound(f"路線 {route_id} 沒有第 {stop_seq} 站")
    dates = ensure_forecast(conn, route_id, day_type)
    rows = load_forecast(conn, route_id, day_type)[stop_seq]

    actuals = []
    if dates:
        marks = ",".join("?" * len(dates))
        sql = _SLOT_SQL.format(extra=f"AND stop_seq = ? AND service_date IN ({marks})")
        for r in conn.execute(sql, (route_id, stop_seq, *dates)):
            actuals.append({"date": r["service_date"], "slot": r["slot"],
                            "boarding": r["boarding"], "alighting": r["alighting"], "onboard": r["onboard"]})

    is_net_flow = (
        conn.execute("SELECT 1 FROM collector_sources WHERE route_id = ?", (route_id,)).fetchone() is not None
        or conn.execute("SELECT 1 FROM records WHERE route_id = ? AND source = 'taipei_live' LIMIT 1",
                        (route_id,)).fetchone() is not None
    )

    return {
        "route_id": route_id,
        "stop_seq": stop_seq,
        "stop_id": stop["stop_id"],
        "stop_name": stop["stop_name"],
        "day_type": day_type,
        "day_type_label": DAY_TYPES[day_type],
        "slots": slot_labels(),
        "dates_used": dates,
        "boarding": [r["boarding"] for r in rows],
        "boarding_lo": [r["boarding_lo"] for r in rows],
        "boarding_hi": [r["boarding_hi"] for r in rows],
        "alighting": [r["alighting"] for r in rows],
        "onboard": [r["onboard"] for r in rows],
        "actuals": actuals,
        "is_net_flow": is_net_flow,
    }
