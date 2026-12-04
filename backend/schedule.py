"""計算最佳排班區間（DFD 4.0）與產生週期班表（DFD 5.0）

4.1 找出各時段全線最擠那一站的載客量（用 80% 預測區間的上緣，比較保守）
4.2 最短班距 = 來回一趟時間（含兩端休息）÷ 可用車數
4.3 最長班距 = min（60 × 座位數 × 目標滿載率 ÷ 每小時尖峰載客量，最長班距上限）
4.4 在區間內選好記的班距；最短 > 最長時標示「車輛不足」
"""
import csv
import io
import json
import math
import sqlite3

from .forecast import ensure_forecast, load_forecast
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


def compute_interval(conn: sqlite3.Connection, route_id: str, day_type: str) -> dict:
    check_day_type(day_type)
    route = get_route(conn, route_id)
    p = route["params"]
    stops = {s["seq"]: s["stop_name"] for s in route["stops"]}
    dates = ensure_forecast(conn, route_id, day_type)
    fc = load_forecast(conn, route_id, day_type)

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
        slots.append({
            "slot": i, "label": slot_labels()[i],
            "peak_load_per_hour": round(peak_hour, 1),
            "peak_stop_seq": peak_seq, "peak_stop_name": stops[peak_seq],
            "min_headway": round(min_hw, 1),
            "max_headway": round(max_hw, 1),
            "recommended": rec,
            "feasible": feasible,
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
    current = _current_trips_per_day(conn, route_id, day_type, dates)
    return {
        "route_id": route_id,
        "day_type": day_type,
        "day_type_label": DAY_TYPES[day_type],
        "has_data": bool(dates),
        "dates_used": dates,
        "params": p,
        "cycle_minutes": cycle,
        "slots": slots,
        "summary": {
            "recommended_trips_per_day": len(departures),
            "current_trips_per_day": current,
            "infeasible_slots": sum(not s["feasible"] for s in slots),
            "max_extra_vehicles": max([s["extra_vehicles"] or 0 for s in slots] + [0]),
            "first_departure": fmt_minutes(departures[0]) if departures else None,
            "last_departure": fmt_minutes(departures[-1]) if departures else None,
        },
    }


def _current_trips_per_day(conn, route_id, day_type, dates) -> float | None:
    if not dates:
        return None
    marks = ",".join("?" * len(dates))
    n = conn.execute(f"SELECT COUNT(DISTINCT service_date || trip_id) FROM records "
                     f"WHERE route_id = ? AND service_date IN ({marks})", (route_id, *dates)).fetchone()[0]
    return round(n / len(dates), 1)


def build_departures(headways: list[int]) -> list[int]:
    """依每個時段的班距排出起站發車時間（一天中的第幾分鐘）"""
    out, t = [], DAY_START
    while t < DAY_END:
        out.append(t)
        t += headways[(t - DAY_START) // SLOT_MIN]
    return out


# ---------- 排班方案（D4）與週期班表 ----------

def create_plan(conn: sqlite3.Connection, route_id: str) -> dict:
    payload = {dt: compute_interval(conn, route_id, dt) for dt in DAY_TYPES}
    cur = conn.execute("INSERT INTO plans (route_id, payload) VALUES (?, ?)",
                       (route_id, json.dumps(payload, ensure_ascii=False)))
    return get_plan(conn, cur.lastrowid, include_payload=False)


def list_plans(conn, route_id: str) -> list[dict]:
    get_route(conn, route_id)
    rows = conn.execute("SELECT plan_id FROM plans WHERE route_id = ? ORDER BY plan_id DESC", (route_id,))
    return [get_plan(conn, r["plan_id"], include_payload=False) for r in rows.fetchall()]


def get_plan(conn, plan_id: int, include_payload: bool = True) -> dict:
    r = conn.execute("SELECT * FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
    if r is None:
        raise NotFound(f"找不到排班方案 {plan_id}")
    payload = json.loads(r["payload"])
    out = {
        "plan_id": r["plan_id"], "route_id": r["route_id"], "status": r["status"],
        "created_at": r["created_at"], "approved_at": r["approved_at"],
        "summary": {dt: v["summary"] | {"has_data": v["has_data"]} for dt, v in payload.items()},
    }
    if include_payload:
        out["payload"] = payload
    return out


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
        "by_hour": [{"hour": f"{h:02d}", "minutes": m} for h, m in sorted(by_hour.items())],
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
