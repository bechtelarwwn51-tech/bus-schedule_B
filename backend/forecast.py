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

from .db import batch_queries
from .repo import NotFound
from .timeslots import (
    DAY_END, DAY_START, DAY_TYPES, HISTORY_DAYS, SLOT_COUNT, SLOT_MIN,
    check_day_type, day_type_of, slot_labels,
)

Z80 = 1.28   # 約 80% 預測區間

_SLOT_SQL = f"""
    SELECT service_date, stop_seq, (m - {DAY_START}) / {SLOT_MIN} AS slot,
           SUM(CASE WHEN quality > 0 THEN 1 ELSE 0 END) AS valid_n,
           SUM(CASE WHEN quality = 0 THEN 1 ELSE 0 END) AS missing_n,
           SUM(CASE WHEN quality > 0 THEN boarding ELSE 0 END) AS boarding,
           SUM(CASE WHEN quality > 0 THEN alighting ELSE 0 END) AS alighting,
           SUM(CASE WHEN quality > 0 THEN onboard ELSE 0 END) AS onboard
    FROM (
        SELECT service_date, stop_seq, boarding, alighting, onboard, quality,
               CAST(substr(arrival_time, 12, 2) AS INTEGER) * 60
             + CAST(substr(arrival_time, 15, 2) AS INTEGER) AS m
        FROM records WHERE route_id = ? {{extra}}
    )
    WHERE m >= {DAY_START} AND m < {DAY_END}
    GROUP BY service_date, stop_seq, slot
"""


def _date_windows(conn, route_id: str, dates: list[str]) -> dict[str, tuple[int, int]]:
    """回傳每一天的有效觀測時段範圍 [min_slot, max_slot]：
    - 一般完整匯入日（CSV / 範例）：全天 (0, SLOT_COUNT - 1)
    - 即時蒐集日（半天剛開機，或當天尚未過完）：僅納入已實際觀測的時段範圍，避免未開機時段被當成 0 人拉低平均
    """
    if not dates:
        return {}
    marks = ",".join("?" * len(dates))
    sql = f"""
        SELECT service_date,
               MAX(CASE WHEN source = 'taipei_live' OR quality = 0 THEN 1 ELSE 0 END) AS is_live,
               MIN(CASE WHEN quality > 0 AND m >= {DAY_START} AND m < {DAY_END} THEN (m - {DAY_START}) / {SLOT_MIN} END) AS min_s,
               MAX(CASE WHEN quality > 0 AND m >= {DAY_START} AND m < {DAY_END} THEN (m - {DAY_START}) / {SLOT_MIN} END) AS max_s
        FROM (
            SELECT service_date, source, quality,
                   CAST(substr(arrival_time, 12, 2) AS INTEGER) * 60
                 + CAST(substr(arrival_time, 15, 2) AS INTEGER) AS m
            FROM records WHERE route_id = ? AND service_date IN ({marks})
        )
        GROUP BY service_date
    """
    windows: dict[str, tuple[int, int]] = {}
    for r in conn.execute(sql, (route_id, *dates)):
        if r["is_live"]:
            if r["min_s"] is not None and r["max_s"] is not None:
                windows[r["service_date"]] = (int(r["min_s"]), int(r["max_s"]))
        else:
            windows[r["service_date"]] = (0, SLOT_COUNT - 1)
    return windows


def _scale_cell(r) -> dict[str, float] | None:
    valid_n = int(r["valid_n"] or 0)
    missing_n = int(r["missing_n"] or 0)
    if valid_n == 0:
        return None
    factor = (valid_n + missing_n) / valid_n if missing_n > 0 else 1.0
    return {
        "boarding": (r["boarding"] or 0) * factor,
        "alighting": (r["alighting"] or 0) * factor,
        "onboard": (r["onboard"] or 0) * factor,
    }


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

    agg: dict[tuple[int, int], dict[str, dict[str, float] | None]] = defaultdict(dict)
    windows = _date_windows(conn, route_id, dates)
    if dates:
        marks = ",".join("?" * len(dates))
        sql = _SLOT_SQL.format(extra=f"AND service_date IN ({marks})")
        for r in conn.execute(sql, (route_id, *dates)):
            agg[(r["stop_seq"], r["slot"])][r["service_date"]] = _scale_cell(r)

    out = []
    for seq in seqs:
        for slot in range(SLOT_COUNT):
            cell = agg.get((seq, slot), {})
            series: dict[str, list[float]] = {"boarding": [], "alighting": [], "onboard": []}
            for d in dates:
                win = windows.get(d)
                if win is None or not (win[0] <= slot <= win[1]):
                    continue
                if d in cell:
                    val = cell[d]
                    if val is None:
                        # 該時段在這一站只有「缺站（quality=0）」紀錄 -> 排除不算，不當成 0
                        continue
                    for k in series:
                        series[k].append(val[k])
                else:
                    for k in series:
                        series[k].append(0.0)
            b, b_sd = predict(series["boarding"])
            a, _ = predict(series["alighting"])
            o, o_sd = predict(series["onboard"])
            out.append((route_id, day_type, seq, slot, round(b, 2), round(max(0.0, b - Z80 * b_sd), 2),
                        round(b + Z80 * b_sd, 2), round(a, 2), round(o, 2), round(o + Z80 * o_sd, 2)))

    with conn:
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


def load_forecast(conn, route_id: str, day_type: str) -> tuple[list[str], dict[int, list[Any]]]:
    """單趟讀取（dates_used, {站序: [各時段的預測列]}），快取未命中時才計算"""
    c_meta, c_rows = batch_queries(conn, [
        ("SELECT dates_used FROM forecast_meta WHERE route_id = ? AND day_type = ?", (route_id, day_type)),
        ("SELECT * FROM forecasts WHERE route_id = ? AND day_type = ? ORDER BY stop_seq, slot", (route_id, day_type)),
    ])
    meta = c_meta.fetchone()
    rows = c_rows.fetchall()
    if meta is None or not rows:
        dates = compute_forecast(conn, route_id, day_type)
        rows = conn.execute(
            "SELECT * FROM forecasts WHERE route_id = ? AND day_type = ? ORDER BY stop_seq, slot",
            (route_id, day_type),
        ).fetchall()
    else:
        dates = json.loads(meta["dates_used"])
    by_stop: dict[int, list] = defaultdict(list)
    for r in rows:
        by_stop[r["stop_seq"]].append(r)
    return dates, by_stop


def route_curves(conn: sqlite3.Connection, route_id: str, day_type: str,
                 preloaded: tuple[list[str], dict[int, list[Any]]] | None = None,
                 stops_in: list[dict] | None = None) -> dict:
    """整條路線每一站的預測曲線（給「排班對照」畫面用）"""
    check_day_type(day_type)
    stops = stops_in if stops_in is not None else conn.execute(
        "SELECT seq, stop_name FROM stops WHERE route_id = ? ORDER BY seq", (route_id,)
    ).fetchall()
    if not stops:
        raise NotFound(f"找不到路線 {route_id}")
    dates, fc = preloaded if preloaded is not None else load_forecast(conn, route_id, day_type)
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
    """單一站點的預測曲線（快取命中時僅需 1～2 趟資料庫查詢）"""
    check_day_type(day_type)
    c_stop, c_meta, c_fc, c_net = batch_queries(conn, [
        ("SELECT stop_id, stop_name FROM stops WHERE route_id = ? AND seq = ?", (route_id, stop_seq)),
        ("SELECT dates_used FROM forecast_meta WHERE route_id = ? AND day_type = ?", (route_id, day_type)),
        ("SELECT * FROM forecasts WHERE route_id = ? AND day_type = ? AND stop_seq = ? ORDER BY slot",
         (route_id, day_type, stop_seq)),
        ("SELECT 1 WHERE EXISTS (SELECT 1 FROM collector_sources WHERE route_id = ?) "
         "OR EXISTS (SELECT 1 FROM records WHERE route_id = ? AND source = 'taipei_live')",
         (route_id, route_id)),
    ])
    stop = c_stop.fetchone()
    if stop is None:
        raise NotFound(f"路線 {route_id} 沒有第 {stop_seq} 站")
    meta = c_meta.fetchone()
    rows = c_fc.fetchall()
    is_net_flow = c_net.fetchone() is not None

    if meta is None or not rows:
        dates = compute_forecast(conn, route_id, day_type)
        rows = conn.execute(
            "SELECT * FROM forecasts WHERE route_id = ? AND day_type = ? AND stop_seq = ? ORDER BY slot",
            (route_id, day_type, stop_seq),
        ).fetchall()
    else:
        dates = json.loads(meta["dates_used"])

    actuals = []
    if dates:
        marks = ",".join("?" * len(dates))
        sql = _SLOT_SQL.format(extra=f"AND stop_seq = ? AND service_date IN ({marks})")
        for r in conn.execute(sql, (route_id, stop_seq, *dates)):
            scaled = _scale_cell(r)
            if scaled is not None:
                actuals.append({
                    "date": r["service_date"], "slot": r["slot"],
                    "boarding": round(scaled["boarding"], 1),
                    "alighting": round(scaled["alighting"], 1),
                    "onboard": round(scaled["onboard"], 1),
                })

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
