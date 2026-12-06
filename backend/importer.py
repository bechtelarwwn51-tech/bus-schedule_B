"""匯入與檢查上下車紀錄（DFD 2.0）

蒐集系統只要給「每一班車、每一站」的原始紀錄；
換算成時段、分平日週末，都由系統自己計算。
"""
import csv
import io
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from .db import batch_queries
from .repo import NotFound

TW = timezone(timedelta(hours=8))
REQUIRED_COLUMNS = [
    "route_id", "direction", "service_date", "trip_id", "stop_seq",
    "stop_id", "arrival_time", "boarding", "alighting", "source",
]
MAX_ERRORS = 100


def parse_csv(text: str) -> tuple[list[tuple[int, dict]], list[str]]:
    """讀取 CSV 文字，回傳 [(行號, 欄位字典)] 與缺少的欄位"""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    header = [h.strip() for h in (reader.fieldnames or [])]
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    rows = []
    for i, raw in enumerate(reader, start=2):          # 第 1 行是欄位名稱
        rows.append((i, {(k or "").strip(): (v or "").strip() for k, v in raw.items()}))
    return rows, missing


def _to_int(value) -> int:
    n = int(str(value).strip())
    if n < 0:
        raise ValueError
    return n


def import_rows(conn: sqlite3.Connection, route_id: str, rows: list[tuple[int, dict]],
                invalidate_forecast: bool = True) -> dict:
    route = conn.execute("SELECT direction FROM routes WHERE route_id = ?", (route_id,)).fetchone()
    if route is None:
        raise NotFound(f"找不到路線 {route_id}")
    stop_map = {r["seq"]: r["stop_id"] for r in conn.execute(
        "SELECT seq, stop_id FROM stops WHERE route_id = ?", (route_id,))}
    n_stops = len(stop_map)

    errors: list[dict] = []
    error_count = 0

    def add_error(line, trip, message):
        nonlocal error_count
        error_count += 1
        if len(errors) < MAX_ERRORS:
            errors.append({"line": line, "trip": trip, "message": message})

    # 第一關：逐列檢查欄位格式
    trips: dict[tuple[str, str], list[dict]] = defaultdict(list)
    bad_trips: set[tuple[str, str]] = set()
    for line, r in rows:
        trip_key = (r.get("service_date", ""), r.get("trip_id", ""))
        trip_label = f"{trip_key[0]} {trip_key[1]}".strip()
        problems = []
        if r.get("route_id") != route_id:
            problems.append(f"route_id 是「{r.get('route_id')}」，應為「{route_id}」")
        if r.get("direction") and r.get("direction") != route["direction"]:
            problems.append(f"direction 是「{r.get('direction')}」，這條路線是「{route['direction']}」")
        if not r.get("trip_id"):
            problems.append("缺少 trip_id")
        try:
            date.fromisoformat(r.get("service_date", ""))
        except ValueError:
            problems.append("service_date 格式錯誤，應為 YYYY-MM-DD")
        seq = None
        try:
            seq = int(r.get("stop_seq", ""))
            if seq not in stop_map:
                problems.append(f"stop_seq {seq} 不在這條路線的站序 1～{n_stops} 之內")
                seq = None
            elif r.get("stop_id") != stop_map[seq]:
                problems.append(f"第 {seq} 站的 stop_id 應為「{stop_map[seq]}」，收到「{r.get('stop_id')}」")
        except ValueError:
            problems.append("stop_seq 必須是整數")
        arrival = None
        try:
            arrival = datetime.fromisoformat(r.get("arrival_time", ""))
            arrival = arrival.replace(tzinfo=TW) if arrival.tzinfo is None else arrival.astimezone(TW)
        except ValueError:
            problems.append("arrival_time 格式錯誤，應為 ISO 8601，例如 2026-11-03T07:12:00+08:00")
        try:
            boarding = _to_int(r.get("boarding", ""))
            alighting = _to_int(r.get("alighting", ""))
        except ValueError:
            problems.append("boarding、alighting 必須是 0 以上的整數")
            boarding = alighting = 0
        source = r.get("source") or "auto"
        if source not in ("auto", "manual", "taipei_live"):
            problems.append("source 必須是 auto、manual 或 taipei_live")
        quality = 1
        if r.get("quality", "") != "":
            try:
                quality = int(r["quality"])
                if quality not in (0, 1, 2, 3):
                    raise ValueError
            except ValueError:
                problems.append("quality 必須是 0、1、2 或 3")
        explicit_onboard = None
        if source == "taipei_live" and r.get("onboard", "") != "":
            try:
                explicit_onboard = _to_int(r["onboard"])
            except ValueError:
                problems.append("onboard 必須是 0 以上的整數")

        if problems:
            add_error(line, trip_label, "；".join(problems))
            bad_trips.add(trip_key)
            continue
        trips[trip_key].append({
            "line": line, "seq": seq, "stop_id": r["stop_id"], "arrival": arrival,
            "boarding": boarding, "alighting": alighting, "source": source,
            "quality": quality, "explicit_onboard": explicit_onboard,
        })

    # 第二關：以「一班車」為單位檢查站序、時間與車上人數
    to_insert = []
    accepted_trips = 0
    for trip_key, items in trips.items():
        if trip_key in bad_trips:
            continue
        label = f"{trip_key[0]} {trip_key[1]}"
        items.sort(key=lambda x: x["seq"])
        seqs = [x["seq"] for x in items]
        first_line = items[0]["line"]
        if seqs != list(range(1, n_stops + 1)):
            add_error(first_line, label, f"這班車的站序不完整或重複：收到 {seqs}，應為 1～{n_stops}")
            bad_trips.add(trip_key)
            continue
        if any(b["arrival"] < a["arrival"] for a, b in zip(items, items[1:])):
            add_error(first_line, label, "到站時間沒有依站序遞增")
            bad_trips.add(trip_key)
            continue
        onboard, rows_out, ok = 0, [], True
        for x in items:
            if x["explicit_onboard"] is not None:
                onboard = x["explicit_onboard"]
            else:
                onboard = onboard - x["alighting"] + x["boarding"]
            if onboard < 0:
                add_error(x["line"], label, f"第 {x['seq']} 站下車人數大於車上人數，車上人數算出 {onboard}")
                ok = False
                break
            rows_out.append((
                route_id, trip_key[0], trip_key[1], x["seq"], x["stop_id"],
                x["arrival"].isoformat(timespec="seconds"),
                x["boarding"], x["alighting"], onboard, x["source"], x["quality"],
            ))
        if not ok:
            bad_trips.add(trip_key)
            continue
        to_insert.extend(rows_out)
        accepted_trips += 1

    if to_insert:
        conn.executemany(
            "INSERT OR REPLACE INTO records (route_id, service_date, trip_id, stop_seq, stop_id, "
            "arrival_time, boarding, alighting, onboard, source, quality) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            to_insert,
        )
        if invalidate_forecast:
            # 手動匯入新資料時，舊的預測結果立即作廢重算；背景蒐集則由背景執行緒平滑更新快取
            conn.execute("DELETE FROM forecast_packs WHERE route_id = ?", (route_id,))
            conn.execute("DELETE FROM forecast_meta WHERE route_id = ?", (route_id,))

    return {
        "total_rows": len(rows),
        "accepted_rows": len(to_insert),
        "rejected_rows": len(rows) - len(to_insert),
        "accepted_trips": accepted_trips,
        "rejected_trips": len(bad_trips),
        "error_count": error_count,
        "errors": errors,
    }


def records_summary(conn: sqlite3.Connection, route_id: str) -> dict:
    from .timeslots import DAY_TYPES, day_type_of

    c_exist, c_rows, c_partial, c_live = batch_queries(conn, [
        ("SELECT 1 FROM routes WHERE route_id = ?", (route_id,)),
        ("""
        SELECT service_date,
               COUNT(DISTINCT trip_id) AS trips,
               COUNT(*) AS n,
               SUM(CASE WHEN quality > 0 THEN 1 ELSE 0 END) AS valid_n,
               SUM(CASE WHEN quality = 0 THEN 1 ELSE 0 END) AS missing_n,
               SUM(CASE WHEN quality IN (1, 2) THEN boarding ELSE 0 END) AS boarding
        FROM records WHERE route_id = ? GROUP BY service_date ORDER BY service_date
        """, (route_id,)),
        ("""
        SELECT COUNT(*) FROM (
            SELECT service_date, trip_id FROM records
            WHERE route_id = ? GROUP BY service_date, trip_id HAVING MIN(quality) = 0
        )
        """, (route_id,)),
        ("SELECT 1 FROM records WHERE route_id = ? AND source = 'taipei_live' LIMIT 1", (route_id,)),
    ])
    if c_exist.fetchone() is None:
        raise NotFound(f"找不到路線 {route_id}")
    rows = c_rows.fetchall()
    partial_trips = c_partial.fetchone()[0]
    has_live = c_live.fetchone() is not None
    by_type = {k: {"label": v, "days": 0, "avg_trips": 0, "avg_boarding": 0} for k, v in DAY_TYPES.items()}
    for r in rows:
        t = by_type[day_type_of(date.fromisoformat(r["service_date"]))]
        t["days"] += 1
        t["avg_trips"] += r["trips"]
        t["avg_boarding"] += (r["boarding"] or 0)
    for t in by_type.values():
        if t["days"]:
            t["avg_trips"] = round(t["avg_trips"] / t["days"], 1)
            t["avg_boarding"] = round(t["avg_boarding"] / t["days"])
    total_trips = sum(r["trips"] for r in rows)
    return {
        "record_count": sum(r["n"] for r in rows),
        "valid_record_count": sum(r["valid_n"] or 0 for r in rows),
        "missing_record_count": sum(r["missing_n"] or 0 for r in rows),
        "trip_count": total_trips,
        "full_trip_count": total_trips - partial_trips,
        "partial_trip_count": partial_trips,
        "day_count": len(rows),
        "first_date": rows[0]["service_date"] if rows else None,
        "last_date": rows[-1]["service_date"] if rows else None,
        "by_day_type": by_type,
        "has_live_source": has_live,
    }
