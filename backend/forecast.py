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

# 到站時間換成「營運日第幾分鐘」：凌晨 00:00～03:59 視為前一營運日 24:00 之後
_M_EXPR = ("(CAST(substr(arrival_time, 12, 2) AS INTEGER) * 60 + CAST(substr(arrival_time, 15, 2) AS INTEGER)"
           " + CASE WHEN CAST(substr(arrival_time, 12, 2) AS INTEGER) < 4 THEN 1440 ELSE 0 END)")

# 即時蒐集日某時段有效人數紀錄占比低於此值，視為該時段缺資料（正常時段約 60%～100%）
MIN_OBSERVED_RATIO = 0.25

_SLOT_SQL = f"""
    SELECT service_date, stop_seq, (m - {DAY_START}) / {SLOT_MIN} AS slot,
           COUNT(*) AS total_n,
           SUM(CASE WHEN quality > 0 THEN 1 ELSE 0 END) AS onboard_n,
           SUM(CASE WHEN quality IN (1, 2) THEN 1 ELSE 0 END) AS flow_n,
           SUM(CASE WHEN quality IN (1, 2) THEN boarding ELSE 0 END) AS boarding,
           SUM(CASE WHEN quality IN (1, 2) THEN alighting ELSE 0 END) AS alighting,
           SUM(CASE WHEN quality > 0 THEN onboard ELSE 0 END) AS onboard
    FROM (
        SELECT service_date, stop_seq, boarding, alighting, onboard, quality,
               {_M_EXPR} AS m
        FROM records WHERE route_id = ? {{extra}}
    )
    WHERE m >= {DAY_START} AND m < {DAY_END}
    GROUP BY service_date, stop_seq, slot
"""


def _stop_date_windows(conn, route_id: str, dates: list[str], seqs: list[int]) -> tuple[
    dict[tuple[str, int], tuple[int, int]],
    dict[tuple[str, int], tuple[int, int]],
    set[str],
]:
    """依（日期, 站序）各自計算有效觀測時段範圍 [min_slot, max_slot]：
    - 一般完整匯入日（CSV / 範例）：全天 (0, SLOT_COUNT - 1)
    - 即時蒐集日：每一站各自依實際已入庫之有效觀測範圍判斷，避免剛開機時後段半途車先入庫、導致前段站點被誤填 0 人
    """
    if not dates or not seqs:
        return {}, {}, set()
    marks = ",".join("?" * len(dates))
    c_live, c_win = batch_queries(conn, [
        (f"SELECT DISTINCT service_date FROM records WHERE route_id = ? AND service_date IN ({marks}) "
         f"AND (source = 'taipei_live' OR quality <> 1)", (route_id, *dates)),
        (f"""
        SELECT service_date, stop_seq,
               MIN(CASE WHEN quality > 0 THEN s END) AS min_ob,
               MAX(CASE WHEN quality > 0 THEN s END) AS max_ob,
               MIN(CASE WHEN quality IN (1, 2) THEN s END) AS min_fl,
               MAX(CASE WHEN quality IN (1, 2) THEN s END) AS max_fl
        FROM (
            SELECT service_date, stop_seq, quality,
                   ({_M_EXPR} - {DAY_START}) / {SLOT_MIN} AS s,
                   {_M_EXPR} AS m
            FROM records WHERE route_id = ? AND service_date IN ({marks})
        )
        WHERE m >= {DAY_START} AND m < {DAY_END}
        GROUP BY service_date, stop_seq
        """, (route_id, *dates)),
    ])
    live_dates = {r[0] for r in c_live.fetchall()}
    ob_win: dict[tuple[str, int], tuple[int, int]] = {}
    fl_win: dict[tuple[str, int], tuple[int, int]] = {}

    for d in dates:
        if d not in live_dates:
            for seq in seqs:
                ob_win[(d, seq)] = (0, SLOT_COUNT - 1)
                fl_win[(d, seq)] = (0, SLOT_COUNT - 1)

    for r in c_win.fetchall():
        d, seq = r["service_date"], int(r["stop_seq"])
        if d in live_dates:
            if r["min_ob"] is not None and r["max_ob"] is not None:
                ob_win[(d, seq)] = (int(r["min_ob"]), int(r["max_ob"]))
            if r["min_fl"] is not None and r["max_fl"] is not None:
                fl_win[(d, seq)] = (int(r["min_fl"]), int(r["max_fl"]))
    return ob_win, fl_win, live_dates


def _scale_cell(r) -> dict[str, float | None] | None:
    total_n = int(r["total_n"] or 0)
    onboard_n = int(r["onboard_n"] or 0)
    flow_n = int(r["flow_n"] or 0)
    if onboard_n == 0:
        return None
    ob_factor = total_n / onboard_n
    if flow_n > 0:
        fl_factor = total_n / flow_n
        b_val: float | None = (r["boarding"] or 0) * fl_factor
        a_val: float | None = (r["alighting"] or 0) * fl_factor
    else:
        # 該時段僅有 quality=3（半途接上首站）：車上人數有效，但上下車差額未知不當成 0
        b_val, a_val = None, None
    return {
        "boarding": b_val,
        "alighting": a_val,
        "onboard": (r["onboard"] or 0) * ob_factor,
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

    agg: dict[tuple[int, int], dict[str, dict[str, float | None] | None]] = defaultdict(dict)
    ob_windows, fl_windows, live_dates = _stop_date_windows(conn, route_id, dates, seqs)
    # 即時蒐集日：該時段整條路線的紀錄中，有效人數（quality > 0）須達一定比例才算有觀測；
    # 否則（蒐集器斷線，或來源暫時沒給人數）視為缺資料，不把未觀測的站當成 0 人
    obs_cnt: dict[tuple[str, int], list[int]] = defaultdict(lambda: [0, 0])   # (日期, 時段) -> [有效筆數, 總筆數]
    if dates:
        marks = ",".join("?" * len(dates))
        sql = _SLOT_SQL.format(extra=f"AND service_date IN ({marks})")
        for r in conn.execute(sql, (route_id, *dates)):
            agg[(r["stop_seq"], r["slot"])][r["service_date"]] = _scale_cell(r)
            cnt = obs_cnt[(r["service_date"], r["slot"])]
            cnt[0] += int(r["onboard_n"] or 0)
            cnt[1] += int(r["total_n"] or 0)
    covered: dict[str, set[int]] = defaultdict(set)
    for (d, slot), (valid, total) in obs_cnt.items():
        if total and valid / total >= MIN_OBSERVED_RATIO:
            covered[d].add(slot)

    def _no_data(d: str, slot: int) -> bool:
        """整條路線該時段沒有任何有效人數 → 視為缺資料，不可當成 0 人"""
        return d in live_dates and slot not in covered[d]

    live_used = [d for d in dates if d in live_dates]
    route_gap = [bool(live_used) and len(live_used) == len(dates) and all(_no_data(d, i) for d in dates)
                 for i in range(SLOT_COUNT)]

    out = []
    for seq in seqs:
        stop_rows: list[list[float] | None] = []
        for slot in range(SLOT_COUNT):
            cell = agg.get((seq, slot), {})
            series: dict[str, list[float]] = {"boarding": [], "alighting": [], "onboard": []}
            for d in dates:
                ob_w = ob_windows.get((d, seq))
                if _no_data(d, slot):
                    continue
                if ob_w is not None and (ob_w[0] <= slot <= ob_w[1]):
                    if d in cell:
                        val = cell[d]
                        if val is not None and val["onboard"] is not None:
                            series["onboard"].append(float(val["onboard"]))
                    else:
                        series["onboard"].append(0.0)

                fl_w = fl_windows.get((d, seq))
                if fl_w is not None and (fl_w[0] <= slot <= fl_w[1]):
                    if d in cell:
                        val = cell[d]
                        if val is not None and val["boarding"] is not None:
                            series["boarding"].append(float(val["boarding"]))
                            series["alighting"].append(float(val["alighting"] or 0.0))
                    else:
                        series["boarding"].append(0.0)
                        series["alighting"].append(0.0)
            # 所有日期在此時段都缺有效人數（整線斷訊，或這站的紀錄全是未觀測），稍後以前後時段內插
            if not series["onboard"] and not series["boarding"] and any(
                    _no_data(d, slot) or (d in cell and cell[d] is None) for d in dates):
                stop_rows.append(None)
                continue
            b, b_sd = predict(series["boarding"])
            a, _ = predict(series["alighting"])
            o, o_sd = predict(series["onboard"])
            stop_rows.append([b, max(0.0, b - Z80 * b_sd), b + Z80 * b_sd, a, o, o + Z80 * o_sd])
        # 只有「整條路線在所有同類型日期都斷訊」的時段才標數據異常；單站零星缺值只默默內插
        anomalies = {i for i in _interpolate_gaps(stop_rows) if route_gap[i]}
        for slot, v in enumerate(stop_rows):
            out.append((route_id, day_type, seq, slot, *(round(x, 2) for x in v), int(slot in anomalies)))

    with conn:
        conn.execute("DELETE FROM forecasts WHERE route_id = ? AND day_type = ?", (route_id, day_type))
        conn.executemany(
            "INSERT INTO forecasts (route_id, day_type, stop_seq, slot, boarding, boarding_lo, boarding_hi, "
            "alighting, onboard, onboard_hi, anomaly) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", out)
        conn.execute("INSERT OR REPLACE INTO forecast_meta (route_id, day_type, dates_used) VALUES (?, ?, ?)",
                     (route_id, day_type, json.dumps(dates)))
    return dates


def _interpolate_gaps(rows: list[list[float] | None]) -> set[int]:
    """缺資料的時段以前後最近有值的時段線性內插，回傳被內插的時段；
    頭尾（只有單側有值）多半是未營運，補 0 且不標異常"""
    interpolated: set[int] = set()
    known = [i for i, v in enumerate(rows) if v is not None]
    for i, v in enumerate(rows):
        if v is not None:
            continue
        lo = max((k for k in known if k < i), default=None)
        hi = min((k for k in known if k > i), default=None)
        if lo is not None and hi is not None:
            t = (i - lo) / (hi - lo)
            rows[i] = [a + (b - a) * t for a, b in zip(rows[lo], rows[hi])]
            interpolated.add(i)
        else:
            rows[i] = [0.0] * 6   # 頭尾缺口不外推，避免收班時段被憑空補上人數
    return interpolated


def _flag(row) -> bool:
    """預測列的數據異常標記（舊快取可能沒有此欄位）"""
    try:
        return bool(row["anomaly"])
    except (KeyError, IndexError):
        return False


def _stale(rows) -> bool:
    """快取的時段數與目前排班時段設定不符（例如時段範圍調整過）時視為過期，需重算"""
    if not rows:
        return True
    n_stops = len({r["stop_seq"] for r in rows})
    return len(rows) != n_stops * SLOT_COUNT or max(r["slot"] for r in rows) != SLOT_COUNT - 1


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
    if meta is None or _stale(rows):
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
        "anomaly": [any(_flag(fc[s["seq"]][i]) for s in stops if i < len(fc[s["seq"]]))
                    for i in range(SLOT_COUNT)],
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

    if meta is None or not rows or len(rows) != SLOT_COUNT:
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
            if scaled is not None and scaled["boarding"] is not None:
                actuals.append({
                    "date": r["service_date"], "slot": r["slot"],
                    "boarding": round(float(scaled["boarding"]), 1),
                    "alighting": round(float(scaled["alighting"] or 0.0), 1),
                    "onboard": round(float(scaled["onboard"] or 0.0), 1),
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
        "anomaly": [_flag(r) for r in rows],
        "actuals": actuals,
        "is_net_flow": is_net_flow,
    }
