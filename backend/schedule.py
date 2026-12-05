"""計算最佳排班區間（DFD 4.0）與產生週期班表（DFD 5.0）

4.1 找出各時段全線最擠那一站的載客量（用 80% 預測區間的上緣，比較保守）
4.2 最短班距 = 來回一趟時間（含兩端休息）÷ 可用車數
4.3 最長班距 = min（60 × 座位數 × 目標滿載率 ÷ 每小時尖峰載客量，最長班距上限）
4.4 在區間內選好記的班距；最短 > 最長時標示「車輛不足」
"""
from datetime import datetime
import csv
import io
import json
import math
import sqlite3

from .db import batch_queries
from .forecast import _flag, load_forecast, route_curves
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
                     ref_date: str | None = None) -> dict:
    check_day_type(day_type)
    route = route_in if route_in is not None else get_route(conn, route_id)
    p = route["params"]
    stops = {s["seq"]: s["stop_name"] for s in route["stops"]}
    dates, fc = preloaded if preloaded is not None else load_forecast(conn, route_id, day_type)
    actual_info = _compute_actual_schedule(conn, route_id, dates, ref_date)

    cycle = 2 * p["one_way_minutes"] + 2 * p["layover_minutes"]
    min_hw = cycle / p["fleet_size"]
    per_trip = p["seat_capacity"] * p["target_load_factor"]
    policy = p["max_headway_minutes"]
    per_hour = 60 / SLOT_MIN

    slots = []
    for i in range(SLOT_COUNT):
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
            "peak_load_per_hour": round(peak_hour, 1),
            "peak_stop_seq": peak_seq, "peak_stop_name": stops[peak_seq],
            "min_headway": round(min_hw, 1),
            "max_headway": round(max_hw, 1),
            "recommended": rec,
            "actual_headway": act_slot["headway"],
            "actual_trips_per_hour": act_slot["trips_per_hour"],
            "feasible": feasible,
            "anomaly": any(_flag(rows[i]) for rows in fc.values()),
            # 車輛不足時：要讓班距縮到最長班距以內，需要再加幾輛車
            "extra_vehicles": 0 if feasible else max(1, math.ceil(cycle / max_hw) - p["fleet_size"]),
        })

    # 平滑：相鄰時段的班距最多差 2 倍，避免忽然從 6 分跳到 30 分（只會縮短班距，不會違反上下界）
    for order in (range(1, SLOT_COUNT), range(SLOT_COUNT - 2, -1, -1)):
        for i in order:
            j = i - 1 if order.step == 1 else i + 1
            cur, nb = slots[i], slots[j]
            if cur["feasible"] and cur["recommended"] > 2 * nb["recommended"]:
                cap = _nice_at_most(2 * nb["recommended"], min_hw, policy)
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

    return {
        "route_id": route_id,
        "day_type": day_type,
        "day_type_label": DAY_TYPES[day_type],
        "has_data": bool(dates),
        "dates_used": dates,
        "available_dates": actual_info["available_dates"],
        "ref_date": actual_info["ref_date"],
        "params": p,
        "cycle_minutes": cycle,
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


def build_departures(headways: list[int]) -> list[int]:
    """依每個時段的班距排出起站發車時間（一天中的第幾分鐘）"""
    out, t = [], DAY_START
    # 舊方案可能是較少時段存的，超出其時段數就停止，避免索引越界
    while t < DAY_END and (t - DAY_START) // SLOT_MIN < len(headways):
        out.append(t)
        t += headways[(t - DAY_START) // SLOT_MIN]
    return out


def compute_overview(conn: sqlite3.Connection, route_id: str, day_type: str) -> dict:
    """排班對照：共用同一份路線與預測資料，省去重複查詢"""
    check_day_type(day_type)
    route = get_route(conn, route_id)
    preloaded = load_forecast(conn, route_id, day_type)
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
    payload = {dt: compute_interval(conn, route_id, dt, route_in=route) for dt in DAY_TYPES}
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
    deps = build_departures([s["recommended"] for s in interval["slots"]])
    stops = route["stops"]
    one_way = route["params"]["one_way_minutes"]
    n = len(stops)
    offsets = [round(one_way * (s["seq"] - 1) / (n - 1)) for s in stops]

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
        "trips": [[fmt_minutes(d + off) for off in offsets] for d in deps],
    }


def timetable_csv(conn, plan_id: int, day_type: str) -> str:
    t = timetable(conn, plan_id, day_type)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["班次"] + t["stops"])
    for i, row in enumerate(t["trips"], start=1):
        w.writerow([i] + row)
    return "﻿" + buf.getvalue()          # 加 BOM，Excel 開中文才不會亂碼
