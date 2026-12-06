"""計算最佳排班區間（DFD 4.0）與產生週期班表（DFD 5.0）

4.1 以「班次起站發車時間」為時段基準（已含行駛時間），找出該時段發出的車沿途最擠那一站的載客量
    （用 80% 預測區間的上緣，比較保守）
4.2 最短班距 = 來回一趟時間（含兩端休息）÷ 可用車數；單程時間優先用該時段實測行駛時間
4.3 最長班距 = min（60 × 座位數 × 目標滿載率 ÷ 每小時尖峰載客量，最長班距上限）
4.4 在區間內選好記的班距；最短 > 最長時標示「車輛不足」
"""
from datetime import datetime
from statistics import median
import csv
import io
import json
import math
import sqlite3
import time

from .db import batch_queries
from .forecast import _flag, _travel, load_forecast, route_curves
from .repo import NotFound, get_route
from .timeslots import (
    DAY_END, DAY_START, DAY_TYPES, SLOT_COUNT, SLOT_MIN,
    check_day_type, fmt_minutes, slot_labels,
)

NICE_HEADWAYS = [3, 4, 5, 6, 8, 10, 12, 15, 20, 30, 40, 60]


def _nice_at_most(limit: float, floor: float, policy: int) -> int | None:
    """在 [floor, limit] 之間、且不超過政策上限的最大好記班距"""
    opts = [h for h in NICE_HEADWAYS if floor <= h <= limit and h <= policy]
    if opts:
        return max(opts)
    whole = math.ceil(floor)                     # 區間太窄，沒有好記的值時取整數
    return whole if whole <= limit and whole <= policy else None


def compute_interval(conn: sqlite3.Connection, route_id: str, day_type: str,
                     route_in: dict | None = None,
                     preloaded: tuple[list[str], dict] | None = None,
                     ref_date: str | None = None, include_travel: bool = False) -> dict:
    check_day_type(day_type)
    route = route_in if route_in is not None else get_route(conn, route_id)
    p = route["params"]
    stops = {s["seq"]: s["stop_name"] for s in route["stops"]}
    dates, fc = preloaded if preloaded is not None else load_forecast(conn, route_id, day_type, "departure")
    actual_info = _cached(("actual", route_id, tuple(dates), ref_date),
                          lambda: _compute_actual_schedule(conn, route_id, dates, ref_date))
    run = _cached(("run", route_id, tuple(dates), route["stops"][-1]["seq"], p["one_way_minutes"]),
                  lambda: _measured_run_times(conn, route_id, dates, route["stops"][-1]["seq"], p["one_way_minutes"]))

    cycle = 2 * p["one_way_minutes"] + 2 * p["layover_minutes"]
    per_trip = p["seat_capacity"] * p["target_load_factor"]
    policy = p["max_headway_minutes"]
    per_hour = 60 / SLOT_MIN

    slots = []
    for i in range(SLOT_COUNT):
        one_way, run_src = run["slots"][i]
        slot_cycle = 2 * one_way + 2 * p["layover_minutes"]
        min_hw = slot_cycle / p["fleet_size"]
        peak_seq, peak = max(((seq, rows[i]["onboard_hi"]) for seq, rows in fc.items()), key=lambda x: x[1])
        peak_hour = peak * per_hour
        demand_hw = 60 * per_trip / peak_hour if peak_hour > 0 else math.inf
        max_hw = min(demand_hw, policy)
        feasible = min_hw <= max_hw
        if feasible:
            rec = _nice_at_most(max_hw, min_hw, policy)
            if rec is None:                     # 理論上不會發生，保險起見
                feasible, rec = False, math.ceil(min_hw)
        else:
            rec = next((h for h in NICE_HEADWAYS if h >= min_hw), math.ceil(min_hw))
        act_slot = actual_info["slot_stats"][i]
        slots.append({
            "slot": i, "label": slot_labels()[i],
            "one_way_minutes": round(one_way, 1), "run_time_source": run_src,
            "cycle_minutes": round(slot_cycle, 1),
            "peak_load_per_hour": round(peak_hour, 1),
            "peak_stop_seq": peak_seq, "peak_stop_name": stops[peak_seq],
            # 第二條時間線：這個時段發的車，預計抵達最擠那一站的時間
            "peak_travel_minutes": round(_travel(fc[peak_seq][i]), 1),
            "peak_arrival": fmt_minutes(round(DAY_START + i * SLOT_MIN + _travel(fc[peak_seq][i]))),
            "min_headway": round(min_hw, 1),
            "max_headway": round(max_hw, 1),
            "recommended": rec,
            "actual_headway": act_slot["headway"],
            "actual_trips_per_hour": act_slot["trips_per_hour"],
            "feasible": feasible,
            # 決定這個時段班距的那一站（最擠的站）用的是內插估計值時才標異常
            "anomaly": _flag(fc[peak_seq][i]),
            # 車輛不足時：要讓班距縮到最長班距以內，需要再加幾輛車
            "extra_vehicles": 0 if feasible else max(1, math.ceil(slot_cycle / max_hw) - p["fleet_size"]),
        })

    # 平滑：相鄰時段的班距最多差 2 倍，避免忽然從 6 分跳到 30 分（只會縮短班距，不會違反上下界）
    for order in (range(1, SLOT_COUNT), range(SLOT_COUNT - 2, -1, -1)):
        for i in order:
            j = i - 1 if order.step == 1 else i + 1
            cur, nb = slots[i], slots[j]
            if cur["feasible"] and cur["recommended"] > 2 * nb["recommended"]:
                cap = _nice_at_most(2 * nb["recommended"], cur["cycle_minutes"] / p["fleet_size"], policy)
                if cap is not None:
                    cur["recommended"] = min(cur["recommended"], cap)

    for s in slots:
        trips_per_hour = 60 / s["recommended"]
        s["trips_per_hour"] = round(trips_per_hour, 1)
        s["expected_load_factor"] = round(s["peak_load_per_hour"] / (trips_per_hour * p["seat_capacity"]), 2)
        s["status"] = "可行" if s["feasible"] else "車輛不足"

    departures = build_departures([s["recommended"] for s in slots])
    rec_by_hour: dict[int, list[str]] = {}
    for d_min in departures:
        rec_by_hour.setdefault(d_min // 60, []).append(f"{d_min % 60:02d}")

    extra: dict = {}
    if include_travel and fc:
        # 存進方案：各時段發車 → 各站的行駛分鐘（依站序），週期班表用來推算各站預估到站時間
        extra["travel_minutes"] = [[round(_travel(fc[st["seq"]][i])) if st["seq"] in fc else None
                                    for st in route["stops"]] for i in range(SLOT_COUNT)]
    return extra | {
        "route_id": route_id,
        "day_type": day_type,
        "day_type_label": DAY_TYPES[day_type],
        "has_data": bool(dates),
        "dates_used": dates,
        "available_dates": actual_info["available_dates"],
        "ref_date": actual_info["ref_date"],
        "params": p,
        "cycle_minutes": cycle,
        "run_time": run["summary"],
        "slot_minutes": SLOT_MIN,
        "day_start": DAY_START,
        "slots": slots,
        "first_stop": route["stops"][0]["stop_name"],
        "last_stop": route["stops"][-1]["stop_name"],
        "actual_timetable": actual_info["timetable"],
        "recommended_timetable": {
            "trip_count": len(departures),
            "by_hour": [{"hour": f"{h % 24:02d}", "minutes": [{"m": m, "inferred": False} for m in ms]}
                        for h, ms in sorted(rec_by_hour.items())],
        },
        "anomaly_slots": [s["label"] for s in slots if s["anomaly"]],
        "summary": {
            "recommended_trips_per_day": len(departures),
            "current_trips_per_day": actual_info["current_trips_per_day"],
            "infeasible_slots": sum(not s["feasible"] for s in slots),
            "max_extra_vehicles": max([s["extra_vehicles"] or 0 for s in slots] + [0]),
            "first_departure": fmt_minutes(departures[0]) if departures else None,
            "last_departure": fmt_minutes(departures[-1]) if departures else None,
        },
    }


# 現行班距、實測行駛時間都要掃描整段歷史紀錄；結果只隨資料變動，在伺服器記憶體保留 60 分鐘
# （與預測重算頻率一致），避免每開一次頁面就重掃一次（Turso 依掃描列數計費）
CACHE_TTL_SEC = 60 * 60
_cache: dict[tuple, tuple[float, object]] = {}


def _cached(key: tuple, fn):
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < CACHE_TTL_SEC:
        return hit[1]
    val = fn()
    if len(_cache) > 200:                       # 簡單上限，避免長時間執行後無限成長
        for k in [k for k, (t, _) in _cache.items() if now - t >= CACHE_TTL_SEC] or list(_cache)[:100]:
            _cache.pop(k, None)
    _cache[key] = (now, val)
    return val


def clear_cache(route_id: str | None = None) -> None:
    for k in [k for k in _cache if route_id is None or k[1] == route_id]:
        _cache.pop(k, None)


RUN_WINDOW_MIN = 30     # 估某時段單程時間時，取發車時間前後 30 分鐘內的完整班次
RUN_MIN_SAMPLES = 3     # 樣本少於此數就改用全日中位數，再不夠才用路線設定值


def _to_service_minutes(iso_str: str) -> float | None:
    try:
        dt = datetime.fromisoformat(iso_str)
    except (TypeError, ValueError):
        return None
    mins = dt.hour * 60 + dt.minute + dt.second / 60.0
    return mins + 24 * 60 if mins < 4 * 60 else mins   # 凌晨跨午夜班次排在當日 24:00 之後


def _measured_run_times(conn, route_id: str, dates: list[str], last_seq: int, param_one_way: float) -> dict:
    """由起訖兩端都有實際觀測（quality > 0）的完整班次，估各發車時段的單程行駛時間（分鐘）"""
    def fetch(date_filter: str, params: tuple) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []   # (發車分鐘, 單程分鐘)
        for r in conn.execute(
            f"SELECT f.arrival_time AS dep, l.arrival_time AS arr FROM records f "
            f"JOIN records l ON l.route_id = f.route_id AND l.service_date = f.service_date "
            f"AND l.trip_id = f.trip_id AND l.stop_seq = ? "
            f"WHERE f.route_id = ? AND f.stop_seq = 1 AND f.quality > 0 AND l.quality > 0 {date_filter}",
            (last_seq, route_id, *params)).fetchall():
            dep, arr = _to_service_minutes(r["dep"]), _to_service_minutes(r["arr"])
            if dep is None or arr is None:
                continue
            if arr < dep:
                arr += 24 * 60
            if 3 <= arr - dep <= 300:          # 排除明顯異常的紀錄
                out.append((dep, arr - dep))
        return out

    samples: list[tuple[float, float]] = []
    if dates and last_seq > 1:
        samples = fetch(f"AND f.service_date IN ({','.join('?' * len(dates))})", tuple(dates))
    overall = median(v for _, v in samples) if len(samples) >= RUN_MIN_SAMPLES else None
    overall_src = "全日實測"
    if overall is None and last_seq > 1:
        # 這個日期類型還沒有完整班次：退而用這條路線其他日期類型的全日中位數
        others = fetch("", ())
        if len(others) >= RUN_MIN_SAMPLES:
            overall, overall_src = median(v for _, v in others), "其他日實測"
    per_slot: list[tuple[float, str]] = []
    for i in range(SLOT_COUNT):
        center = DAY_START + i * SLOT_MIN + SLOT_MIN / 2
        near = [v for t, v in samples if abs(t - center) <= RUN_WINDOW_MIN + SLOT_MIN / 2]
        if len(near) >= RUN_MIN_SAMPLES:
            per_slot.append((median(near), "實測"))
        elif overall is not None:
            per_slot.append((overall, overall_src))
        else:
            per_slot.append((float(param_one_way), "路線設定"))
    return {
        "slots": per_slot,
        "summary": {
            "trips": len(samples),
            "median_one_way": round(overall, 1) if overall is not None else None,
            "param_one_way": param_one_way,
            "min_one_way": round(min(v for v, _ in per_slot), 1),
            "max_one_way": round(max(v for v, _ in per_slot), 1),
        },
    }


MAX_ACTUAL_GAP_MIN = 90.0   # 兩班車間隔超過 90 分鐘視為收班或蒐集中斷，不計入連續班距


def _day_slot_rates(dep_minutes: list[float]) -> dict[int, float]:
    """由單日排序後的起站發車分鐘數，計算每個有涵蓋時段的『30 分鐘折算班次數』"""
    rates: dict[int, float] = {}
    if not dep_minutes:
        return rates
    if len(dep_minutes) == 1:
        m = dep_minutes[0]
        if DAY_START <= m < DAY_END:
            s = int((m - DAY_START) // SLOT_MIN)
            rates[s] = 1.0
        return rates

    for t0, t1 in zip(dep_minutes, dep_minutes[1:]):
        gap = max(0.5, t1 - t0)
        if gap > MAX_ACTUAL_GAP_MIN:
            continue
        lo = max(float(DAY_START), t0)
        hi = min(float(DAY_END), t1)
        if hi <= lo:
            continue
        s_first = int((lo - DAY_START) // SLOT_MIN)
        s_last = min(SLOT_COUNT - 1, int((hi - 1e-6 - DAY_START) // SLOT_MIN))
        for s in range(s_first, s_last + 1):
            s_lo = DAY_START + s * SLOT_MIN
            s_hi = s_lo + SLOT_MIN
            overlap = min(hi, s_hi) - max(lo, s_lo)
            if overlap > 0:
                rates[s] = rates.get(s, 0.0) + overlap / gap

    # 若首尾單點落在營運時段但與鄰班斷開超過 90 分鐘，仍保留單班計數
    for m in dep_minutes:
        if DAY_START <= m < DAY_END:
            s = int((m - DAY_START) // SLOT_MIN)
            if s not in rates:
                rates[s] = 1.0
    return rates


def _compute_actual_schedule(conn, route_id: str, dates: list[str], ref_date: str | None) -> dict:
    empty_slots = [{"headway": None, "trips_per_hour": None} for _ in range(SLOT_COUNT)]
    if not dates:
        return {
            "current_trips_per_day": None,
            "available_dates": [],
            "ref_date": None,
            "slot_stats": empty_slots,
            "timetable": {"mode": "avg", "label": "時段內平均班表", "trip_count": 0, "has_inferred": False, "by_hour": []},
        }

    marks = ",".join("?" * len(dates))
    c_deps, c_first = batch_queries(conn, [
        (f"SELECT service_date, trip_id, arrival_time, quality FROM records "
         f"WHERE route_id = ? AND stop_seq = 1 AND service_date IN ({marks}) "
         f"ORDER BY service_date, arrival_time", (route_id, *dates)),
        (f"SELECT service_date, MIN(arrival_time) AS first_obs FROM records "
         f"WHERE route_id = ? AND service_date IN ({marks}) AND quality > 0 "
         f"GROUP BY service_date", (route_id, *dates)),
    ])

    def _to_mins(iso_str: str) -> float | None:
        try:
            dt = datetime.fromisoformat(iso_str)
            mins = dt.hour * 60 + dt.minute + dt.second / 60.0
            # 凌晨跨午夜班次（00:00～03:59）排在當日 24:00 之後
            return mins + 24 * 60 if mins < 4 * 60 else mins
        except ValueError:
            return None

    first_obs_min: dict[str, float] = {}
    for r in c_first.fetchall():
        if r["first_obs"]:
            m = _to_mins(r["first_obs"])
            if m is not None:
                first_obs_min[r["service_date"]] = m

    by_date: dict[str, list[tuple[float, int]]] = {d: [] for d in dates}
    for r in c_deps.fetchall():
        mins = _to_mins(r["arrival_time"])
        if mins is not None:
            by_date.setdefault(r["service_date"], []).append((mins, int(r["quality"])))

    for d in by_date:
        by_date[d].sort(key=lambda x: x[0])

    total_trips = sum(len(v) for v in by_date.values())
    current_avg = round(total_trips / len(dates), 1) if dates else None
    available_dates = [
        {"date": d, "trips": len(by_date.get(d, []))}
        for d in reversed(dates)
    ]

    chosen_date = ref_date if (ref_date and ref_date in by_date) else None
    target_dates = [chosen_date] if chosen_date else dates

    slot_rates_list: list[list[float]] = [[] for _ in range(SLOT_COUNT)]
    for d in target_dates:
        day_items = by_date.get(d, [])
        cutoff = first_obs_min.get(d, 0.0) - 3.0
        # 排除開機前已發車、僅靠後段反推回起站的半途車（因開機前已有其他班次完跑未收錄，納入會低估發車密度）
        clean_mins = [m for m, q in day_items if q > 0 or m >= cutoff]
        if not clean_mins and chosen_date:
            clean_mins = [m for m, _ in day_items]
        day_rates = _day_slot_rates(clean_mins)
        for s, val in day_rates.items():
            slot_rates_list[s].append(val)

    slot_stats = []
    for s in range(SLOT_COUNT):
        vals = slot_rates_list[s]
        if not vals:
            slot_stats.append({"headway": None, "trips_per_hour": None})
            continue
        avg_slot_trips = sum(vals) / len(vals)
        tph = avg_slot_trips * (60 / SLOT_MIN)
        if tph <= 0.05:
            slot_stats.append({"headway": None, "trips_per_hour": 0.0})
        else:
            hw = min(120.0, 60.0 / tph)
            slot_stats.append({"headway": round(hw, 1), "trips_per_hour": round(tph, 1)})

    # 產生現行班表（指定某一天：真實發車時刻；時段內平均：依各時段平均班距排出代表班表）
    by_hour: dict[int, list[dict]] = {}
    has_inferred = False
    if chosen_date:
        day_deps = by_date.get(chosen_date, [])
        for mins, q in day_deps:
            total_m = int(round(mins))
            inferred = (q == 0)
            if inferred:
                has_inferred = True
            by_hour.setdefault(total_m // 60, []).append({"m": f"{total_m % 60:02d}", "inferred": inferred})
        tt_count = len(day_deps)
        tt_label = f"{chosen_date} 實際發車班表"
        tt_mode = "date"
    else:
        avg_deps = _build_average_departures([st["headway"] for st in slot_stats])
        for d_min in avg_deps:
            by_hour.setdefault(d_min // 60, []).append({"m": f"{d_min % 60:02d}", "inferred": False})
        tt_count = len(avg_deps)
        tt_label = f"現行時段平均班表（{len(dates)} 天平均）"
        tt_mode = "avg"

    return {
        "current_trips_per_day": current_avg,
        "available_dates": available_dates,
        "ref_date": chosen_date,
        "slot_stats": slot_stats,
        "timetable": {
            "mode": tt_mode,
            "label": tt_label,
            "trip_count": tt_count,
            "has_inferred": has_inferred,
            "by_hour": [{"hour": f"{h % 24:02d}", "minutes": ms} for h, ms in sorted(by_hour.items())],
        },
    }


def _build_average_departures(slot_headways: list[float | None]) -> list[int]:
    """依有觀測資料的時段平均班距排出代表性時刻表（未蒐集時段自動跳過不亂補）"""
    out: list[int] = []
    t = float(DAY_START)
    while t < DAY_END:
        s = int((t - DAY_START) // SLOT_MIN)
        hw = slot_headways[s]
        if hw is None:
            # 這個時段尚無觀測資料，跳至下一個時段起點檢查
            t = float(DAY_START + (s + 1) * SLOT_MIN)
            continue
        out.append(int(round(t)))
        t += max(2.0, hw)
    return out


def build_departures(headways: list[int], start: int = DAY_START, slot_min: int = SLOT_MIN) -> list[int]:
    """依每個時段的班距排出起站發車時間（一天中的第幾分鐘）；舊方案可傳入當時的起點與時段長度"""
    out, t = [], start
    end = start + len(headways) * slot_min
    while t < end:
        out.append(t)
        t += headways[(t - start) // slot_min]
    return out


def _plan_slot_layout(interval: dict) -> tuple[int, int]:
    """方案存檔時的（起始分鐘, 時段長度）；舊方案沒存這兩個值，由第一個時段標籤推回，時段長度當時固定 30 分鐘"""
    if "day_start" in interval and "slot_minutes" in interval:
        return int(interval["day_start"]), int(interval["slot_minutes"])
    hh, mm = (int(x) for x in interval["slots"][0]["label"].split(":"))
    return hh * 60 + mm, 30


def compute_overview(conn: sqlite3.Connection, route_id: str, day_type: str) -> dict:
    """排班對照：共用同一份路線與預測資料，省去重複查詢"""
    check_day_type(day_type)
    route = get_route(conn, route_id)
    preloaded = load_forecast(conn, route_id, day_type, "departure")
    return {
        "interval": compute_interval(conn, route_id, day_type, route_in=route, preloaded=preloaded),
        "curves": route_curves(conn, route_id, day_type, preloaded=preloaded, stops_in=route["stops"]),
    }


# ---------- 排班方案（D4）與週期班表 ----------

def _format_plan_row(r, include_payload: bool = True) -> dict:
    payload = json.loads(r["payload"])
    out = {
        "plan_id": r["plan_id"], "route_id": r["route_id"], "status": r["status"],
        "created_at": r["created_at"], "approved_at": r["approved_at"],
        "summary": {dt: v["summary"] | {"has_data": v["has_data"]} for dt, v in payload.items()},
    }
    if include_payload:
        out["payload"] = payload
    return out


def create_plan(conn: sqlite3.Connection, route_id: str) -> dict:
    route = get_route(conn, route_id)
    payload = {dt: compute_interval(conn, route_id, dt, route_in=route, include_travel=True) for dt in DAY_TYPES}
    cur = conn.execute("INSERT INTO plans (route_id, payload) VALUES (?, ?)",
                       (route_id, json.dumps(payload, ensure_ascii=False)))
    return get_plan(conn, cur.lastrowid, include_payload=False)


def list_plans(conn, route_id: str) -> list[dict]:
    c_exist, c_plans = batch_queries(conn, [
        ("SELECT 1 FROM routes WHERE route_id = ?", (route_id,)),
        ("SELECT * FROM plans WHERE route_id = ? ORDER BY plan_id DESC", (route_id,)),
    ])
    if c_exist.fetchone() is None:
        raise NotFound(f"找不到路線 {route_id}")
    return [_format_plan_row(r, include_payload=False) for r in c_plans.fetchall()]


def get_plan(conn, plan_id: int, include_payload: bool = True) -> dict:
    r = conn.execute("SELECT * FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
    if r is None:
        raise NotFound(f"找不到排班方案 {plan_id}")
    return _format_plan_row(r, include_payload=include_payload)


def approve_plan(conn, plan_id: int) -> dict:
    """核定方案；同一路線先前核定的方案改為「已被取代」"""
    plan = get_plan(conn, plan_id, include_payload=False)
    conn.execute("UPDATE plans SET status = '已被取代' WHERE route_id = ? AND status = '已核定' AND plan_id <> ?",
                 (plan["route_id"], plan_id))
    conn.execute("UPDATE plans SET status = '已核定', approved_at = datetime('now', '+8 hours') WHERE plan_id = ?",
                 (plan_id,))
    return get_plan(conn, plan_id, include_payload=False)


def timetable(conn, plan_id: int, day_type: str) -> dict:
    check_day_type(day_type)
    plan = get_plan(conn, plan_id)
    route = get_route(conn, plan["route_id"])
    interval = plan["payload"][day_type]
    start, slot_min = _plan_slot_layout(interval)
    deps = build_departures([s["recommended"] for s in interval["slots"]], start, slot_min)
    stops = route["stops"]
    n = len(stops)

    travel = interval.get("travel_minutes")

    def offsets_for(dep: int) -> list[int]:
        """各站相對起站的到站分鐘：優先用方案存的各站實測行駛時間；舊方案用該時段單程時間（或路線設定值）按站序比例分配"""
        i = min(len(interval["slots"]) - 1, (dep - start) // slot_min)
        if travel and len(travel[i]) == n and all(v is not None for v in travel[i]) and travel[i][-1] > 0:
            return [int(v) for v in travel[i]]
        one_way = interval["slots"][i].get("one_way_minutes") or route["params"]["one_way_minutes"]
        return [round(one_way * (s["seq"] - 1) / max(1, n - 1)) for s in stops]

    by_hour: dict[int, list[str]] = {}
    for d in deps:
        by_hour.setdefault(d // 60, []).append(f"{d % 60:02d}")
    return {
        "plan_id": plan_id, "route_id": route["route_id"], "route_name": route["route_name"],
        "direction": route["direction"], "status": plan["status"],
        "day_type": day_type, "day_type_label": DAY_TYPES[day_type],
        "first_stop": stops[0]["stop_name"], "last_stop": stops[-1]["stop_name"],
        "trip_count": len(deps),
        "by_hour": [{"hour": f"{h % 24:02d}", "minutes": m} for h, m in sorted(by_hour.items())],
        "stops": [s["stop_name"] for s in stops],
        "trips": [[fmt_minutes(d + off) for off in offsets_for(d)] for d in deps],
        "travel_source": "實測行駛時間" if travel else "單程時間按站序平均分配",
    }


def timetable_csv(conn, plan_id: int, day_type: str) -> str:
    t = timetable(conn, plan_id, day_type)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["班次"] + t["stops"])
    for i, row in enumerate(t["trips"], start=1):
        w.writerow([i] + row)
    return "﻿" + buf.getvalue()          # 加 BOM，Excel 開中文才不會亂碼
