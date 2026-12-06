"""臺北市公車公開動態串接：路線搜尋匯入（GetRoute / GetStop）與車上人數自動蒐集（BusSeatEvent）

資料來源（臺北市公共運輸處公開免金鑰端點）：
- GetRoute.gz     路線基本資料（Id、pathAttributeId、nameZh、起訖站、尖離峰班距）
- GetStop.gz      各路線去返程站序與站牌代碼
- BusSeatEvent.gz 即時到離站與車上人數（RemainingNum）、擁擠度（Level: 0 舒適 / 1 一般 / 2 擁擠）
"""
from __future__ import annotations

import asyncio
import gzip
import json
import math
import os
import re
import threading
import time
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .db import batch_queries, db_mode, get_conn
from .forecast import mark_dirty, refresh_dirty
from .importer import import_rows
from .repo import NotFound
from .timeslots import day_type_of

TW = timezone(timedelta(hours=8))
BLOB_BASE = "https://tcgbusfs.blob.core.windows.net/blobbus"

CATALOG_TTL_SEC = 3600
SEAT_TTL_SEC = 15
TRIP_STALE_MIN = 25          # 超過 25 分鐘未更新視為已到站收班或折返
NEW_TRIP_GAP_MIN = 45        # 同一輛車間隔超過 45 分鐘視為新的一趟
LEVEL_LABELS = {0: "舒適", 1: "一般", 2: "擁擠"}

_lock = threading.Lock()
_catalog_cache: dict[str, Any] = {"ts": 0.0, "routes": {}, "stops": {}, "alias_to_seq": {}}
_seat_cache: dict[str, Any] = {"ts": 0.0, "events": []}


def now_tw() -> datetime:
    return datetime.now(TW)


def is_quiet_hours(dt: datetime | None = None) -> bool:
    """台灣時間 00:40～05:00 收班休眠，不發送外部請求"""
    t = dt or now_tw()
    minutes = t.hour * 60 + t.minute
    return 40 <= minutes < 5 * 60


def service_date_of(dt: datetime) -> str:
    """跨午夜（凌晨 00:00～03:59）仍歸屬前一個營運日"""
    return (dt - timedelta(hours=4)).date().isoformat()


def _fetch_bus_info(filename: str, timeout: int = 20) -> list[dict[str, Any]]:
    req = urllib.request.Request(
        f"{BLOB_BASE}/{filename}",
        headers={"User-Agent": "BusScheduleSystem/1.0", "Accept-Encoding": "identity"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    payload = json.loads(gzip.decompress(raw).decode("utf-8"))
    if isinstance(payload, dict):
        return payload.get("BusInfo") or []
    return payload if isinstance(payload, list) else []


def _parse_headway_pair(val: Any) -> tuple[int | None, int | None]:
    """解析臺北市班距字串，例如 '0715' -> (7, 15)，'20' -> (20, 20)"""
    s = re.sub(r"\D", "", str(val or ""))
    if len(s) == 4:
        lo, hi = int(s[:2]), int(s[2:])
        if lo > 0 and hi >= lo:
            return lo, hi
    if 1 <= len(s) <= 2 and int(s) > 0:
        v = int(s)
        return v, v
    return None, None


def get_catalog(force: bool = False) -> dict[str, Any]:
    with _lock:
        if not force and _catalog_cache["routes"] and (time.monotonic() - _catalog_cache["ts"] < CATALOG_TTL_SEC):
            return _catalog_cache

    raw_routes = _fetch_bus_info("GetRoute.gz")
    raw_stops = _fetch_bus_info("GetStop.gz")

    grouped_stops: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for s in raw_stops:
        rid = str(s.get("routeId", "")).strip()
        gb = str(s.get("goBack", "")).strip()
        if rid and gb in ("0", "1"):
            grouped_stops[(rid, gb)].append(s)

    stops_out: dict[tuple[str, str], list[dict[str, Any]]] = {}
    alias_to_seq: dict[tuple[str, str], dict[str, int]] = {}
    for key, items in grouped_stops.items():
        items.sort(key=lambda x: (int(x.get("seqNo") or 0), int(x.get("Id") or 0)))
        dedup: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_seq_name: dict[tuple[int, str], int] = {}
        alias_map: dict[str, int] = {}
        for item in items:
            sid = str(item.get("Id", "")).strip()
            name = str(item.get("nameZh") or "").strip()
            seq_no = int(item.get("seqNo") or 0)
            if not sid or not name:
                continue
            if (seq_no, name) in seen_seq_name:
                alias_map[sid] = seen_seq_name[(seq_no, name)]
                continue
            if sid in seen_ids:
                continue
            seen_ids.add(sid)
            logical_seq = len(dedup) + 1
            seen_seq_name[(seq_no, name)] = logical_seq
            alias_map[sid] = logical_seq
            dedup.append({"seq": logical_seq, "stop_id": sid, "stop_name": name})
        if len(dedup) >= 2:
            stops_out[key] = dedup
            alias_to_seq[key] = alias_map

    routes_out: dict[str, dict[str, Any]] = {}
    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in raw_routes:
        rid = str(r.get("Id", "")).strip()
        if rid:
            by_id[rid].append(r)

    for rid, group in by_id.items():
        first = group[0]
        match_ids = sorted({
            rid,
            *(str(x.get("pathAttributeId")).strip() for x in group if x.get("pathAttributeId") is not None),
        })
        providers = sorted({str(x.get("providerName", "")).strip() for x in group if x.get("providerName")})
        try:
            dist = float(first.get("distance") or 0)
        except ValueError:
            dist = 0.0
        n_go = len(stops_out.get((rid, "0"), []))
        n_back = len(stops_out.get((rid, "1"), []))
        if n_go < 2 and n_back < 2:
            continue
        routes_out[rid] = {
            "tp_route_id": rid,
            "name_zh": str(first.get("nameZh") or "").strip(),
            "departure_zh": str(first.get("departureZh") or "").strip(),
            "destination_zh": str(first.get("destinationZh") or "").strip(),
            "providers": providers,
            "match_ids": match_ids,
            "distance_km": dist,
            "peak_headway": str(first.get("peakHeadway") or ""),
            "off_peak_headway": str(first.get("offPeakHeadway") or ""),
            "stops_go": n_go,
            "stops_back": n_back,
        }

    with _lock:
        _catalog_cache["ts"] = time.monotonic()
        _catalog_cache["routes"] = routes_out
        _catalog_cache["stops"] = stops_out
        _catalog_cache["alias_to_seq"] = alias_to_seq
        return _catalog_cache


def get_live_seat_events(force: bool = False) -> list[dict[str, Any]]:
    with _lock:
        if not force and _seat_cache["events"] and (time.monotonic() - _seat_cache["ts"] < SEAT_TTL_SEC):
            return _seat_cache["events"]
    events = _fetch_bus_info("BusSeatEvent.gz")
    with _lock:
        _seat_cache["ts"] = time.monotonic()
        _seat_cache["events"] = events
    return events


def _valid_seat_event(ev: dict[str, Any]) -> bool:
    rem = ev.get("RemainingNum")
    lvl = ev.get("Level")
    if rem is None or lvl is None:
        return False
    try:
        if int(rem) < 0 or int(lvl) < 0:
            return False
    except (TypeError, ValueError):
        return False
    return str(ev.get("BusStatus", "")) == "0" and str(ev.get("DutyStatus", "")) != "2"


def _count_live_by_match_id(events: list[dict[str, Any]]) -> dict[tuple[str, str], set[str]]:
    counts: dict[tuple[str, str], set[str]] = defaultdict(set)
    for ev in events:
        if not _valid_seat_event(ev):
            continue
        m_id = str(ev.get("RouteID", "")).strip()
        gb = str(ev.get("GoBack", "")).strip()
        bus_id = str(ev.get("BusID", "")).strip()
        if m_id and gb in ("0", "1") and bus_id:
            counts[(m_id, gb)].add(bus_id)
    return counts


def search_taipei_routes(query: str = "", limit: int = 30) -> list[dict[str, Any]]:
    cat = get_catalog()
    try:
        events = get_live_seat_events()
    except Exception:
        events = []
    live_map = _count_live_by_match_id(events)

    q = query.strip().lower()
    matched = []
    for rid, r in cat["routes"].items():
        name_l = r["name_zh"].lower()
        dep_l = r["departure_zh"].lower()
        dst_l = r["destination_zh"].lower()
        if q:
            if q == name_l or q == rid.lower():
                rank = 0
            elif name_l.startswith(q):
                rank = 1
            elif q in name_l:
                rank = 2
            elif q in dep_l or q in dst_l:
                rank = 3
            else:
                continue
        else:
            rank = 0

        go_buses: set[str] = set()
        back_buses: set[str] = set()
        for mid in r["match_ids"]:
            go_buses |= live_map.get((mid, "0"), set())
            back_buses |= live_map.get((mid, "1"), set())

        matched.append((
            rank,
            -(len(go_buses) + len(back_buses)),
            r["name_zh"],
            {
                "tp_route_id": rid,
                "route_name": r["name_zh"],
                "departure_zh": r["departure_zh"],
                "destination_zh": r["destination_zh"],
                "providers": r["providers"],
                "stops_go": r["stops_go"],
                "stops_back": r["stops_back"],
                "live_buses_go": len(go_buses),
                "live_buses_back": len(back_buses),
                "live_buses_total": len(go_buses) + len(back_buses),
            },
        ))

    matched.sort(key=lambda x: (x[0], x[1], x[2]))
    return [m[3] for m in matched[: max(1, min(limit, 100))]]


def get_taipei_route_template(tp_route_id: str, go_back: str = "0") -> dict[str, Any]:
    if go_back not in ("0", "1"):
        raise ValueError("go_back 必須是 '0'（去程）或 '1'（返程）")
    cat = get_catalog()
    r = cat["routes"].get(str(tp_route_id).strip())
    if r is None:
        raise NotFound(f"找不到臺北市公車路線代碼 {tp_route_id}")
    stops = cat["stops"].get((r["tp_route_id"], go_back))
    if not stops or len(stops) < 2:
        raise ValueError(f"路線 {r['name_zh']} 沒有這個方向的站牌資料")

    try:
        events = get_live_seat_events()
    except Exception:
        events = []
    live_map = _count_live_by_match_id(events)
    live_buses: set[str] = set()
    for mid in r["match_ids"]:
        live_buses |= live_map.get((mid, go_back), set())
        live_buses |= live_map.get((mid, "1" if go_back == "0" else "0"), set())

    n_stops = len(stops)
    if r["distance_km"] > 2:
        one_way = round((r["distance_km"] / 2) / 18 * 60)
    else:
        one_way = round(n_stops * 1.5)
    one_way = max(15, min(120, one_way))
    layover = 10

    peak_lo, _ = _parse_headway_pair(r["peak_headway"])
    _, off_hi = _parse_headway_pair(r["off_peak_headway"])
    max_hw = max(10, min(60, off_hi or 30))
    cycle = 2 * (one_way + layover)
    est_fleet = math.ceil(cycle / (peak_lo or 10))
    fleet_size = max(4, max(est_fleet, len(live_buses)))

    direction = "去程" if go_back == "0" else "返程"
    return {
        "route_id": f"TP_{r['tp_route_id']}_{go_back}",
        "route_name": r["name_zh"],
        "direction": direction,
        "stops": stops,
        "params": {
            "seat_capacity": 60,
            "fleet_size": fleet_size,
            "one_way_minutes": one_way,
            "layover_minutes": layover,
            "target_load_factor": 0.8,
            "max_headway_minutes": max_hw,
        },
        "collector": {
            "tp_route_id": r["tp_route_id"],
            "tp_match_ids": r["match_ids"],
            "tp_route_name": r["name_zh"],
            "go_back": go_back,
            "enabled": True,
        },
        "meta": {
            "departure_zh": r["departure_zh"],
            "destination_zh": r["destination_zh"],
            "providers": r["providers"],
            "live_buses_now": len(live_buses),
        },
    }


def _parse_data_time(raw: Any) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=TW) if dt.tzinfo is None else dt.astimezone(TW)
    except ValueError:
        return None


MAX_PASS_GAP = 4             # 連續跳過不超過 4 站視為「過站不停」（quality=2）；超過視為斷訊缺站（quality=0）


def _finalize_trip_rows(
    route_id: str,
    direction: str,
    stop_list: list[dict[str, Any]],
    service_date: str,
    trip_id: str,
    stops_obs: dict[str, dict[str, Any]],
) -> list[tuple[int, dict[str, str]]] | None:
    """組裝完跑或收班班次（只要觀測滿 3 站以上即保留入庫）：
    - quality = 1：實際觀測到站點人數（車上人數與淨上下車皆有效）
    - quality = 2：前後短距離內皆有訊號，中間小站過站不停（延續車上人數，納入預測）
    - quality = 3：半途或斷訊後重新接上之首站（車上人數真實有效納入預測；淨上下車因缺前站則排除不算）
    - quality = 0：半途才開始錄的前段、長距離斷訊或提早失聯的尾段（存檔留底，預測時排除）
    """
    n_stops = len(stop_list)
    if n_stops < 2 or not stops_obs:
        return None

    obs_seqs = sorted(int(k) for k in stops_obs.keys() if 1 <= int(k) <= n_stops)
    if len(obs_seqs) < min(3, n_stops) or obs_seqs[-1] <= obs_seqs[0]:
        return None

    obs_ts: dict[int, float] = {}
    obs_onboard: dict[int, int] = {}
    prev_ts = 0.0
    for seq in obs_seqs:
        entry = stops_obs[str(seq)]
        dt = datetime.fromisoformat(entry["arrival"])
        ts = max(prev_ts, dt.timestamp())
        obs_ts[seq] = ts
        obs_onboard[seq] = max(0, int(entry["onboard"]))
        prev_ts = ts

    span_stops = max(1, obs_seqs[-1] - obs_seqs[0])
    avg_step_sec = max(25.0, (obs_ts[obs_seqs[-1]] - obs_ts[obs_seqs[0]]) / span_stops)

    full_ts: dict[int, float] = {}
    full_onboard: dict[int, int] = {}
    full_quality: dict[int, int] = {}

    # 1. 第一個觀測站之前的站點：屬於半途才開始記錄的未觀測區段 -> quality = 0
    first_k = obs_seqs[0]
    for s in range(1, first_k):
        full_ts[s] = obs_ts[first_k] - (first_k - s) * avg_step_sec
        full_onboard[s] = 0
        full_quality[s] = 0

    # 2. 觀測站與中間區段
    for idx, k in enumerate(obs_seqs):
        full_ts[k] = obs_ts[k]
        full_onboard[k] = 0 if k == n_stops else obs_onboard[k]
        full_quality[k] = 1
        if idx + 1 < len(obs_seqs):
            nxt = obs_seqs[idx + 1]
            is_short_pass = (nxt - k) <= (MAX_PASS_GAP + 1)
            for s in range(k + 1, nxt):
                ratio = (s - k) / (nxt - k)
                full_ts[s] = obs_ts[k] + (obs_ts[nxt] - obs_ts[k]) * ratio
                if is_short_pass:
                    full_onboard[s] = obs_onboard[k]
                    full_quality[s] = 2
                else:
                    full_onboard[s] = 0
                    full_quality[s] = 0

    # 3. 最後一個觀測站之後的尾段
    last_k = obs_seqs[-1]
    near_terminal = (n_stops - last_k) <= MAX_PASS_GAP
    for s in range(last_k + 1, n_stops + 1):
        full_ts[s] = obs_ts[last_k] + (s - last_k) * avg_step_sec
        if near_terminal:
            full_onboard[s] = 0 if s == n_stops else obs_onboard[last_k]
            full_quality[s] = 2
        else:
            full_onboard[s] = 0
            full_quality[s] = 0

    rows: list[tuple[int, dict[str, str]]] = []
    prev_onboard = 0
    for stop in stop_list:
        seq = stop["seq"]
        q = full_quality[seq]
        arr_iso = datetime.fromtimestamp(full_ts[seq], tz=TW).isoformat(timespec="seconds")
        if q == 0:
            boarding, alighting, cur_onboard = 0, 0, 0
        else:
            cur_onboard = max(0, int(full_onboard[seq]))
            if seq == 1 or full_quality[seq - 1] > 0:
                delta = cur_onboard - prev_onboard
                boarding = max(0, delta)
                alighting = max(0, -delta)
            else:
                # 剛從未觀測區段接上第一筆觀測：標記 quality=3，保留真實車上人數，且不將未知差額當成 0 上車拉低平均
                q = 3
                boarding, alighting = 0, 0
        prev_onboard = cur_onboard
        rows.append((
            seq,
            {
                "route_id": route_id,
                "direction": direction,
                "service_date": service_date,
                "trip_id": trip_id,
                "stop_seq": str(seq),
                "stop_id": stop["stop_id"],
                "arrival_time": arr_iso,
                "boarding": str(boarding),
                "alighting": str(alighting),
                "onboard": str(cur_onboard),
                "source": "taipei_live",
                "quality": str(q),
            },
        ))
    return rows


def set_collector_enabled(conn, route_id: str, enabled: bool) -> dict[str, Any]:
    cur = conn.execute(
        "UPDATE collector_sources SET enabled = ? WHERE route_id = ?",
        (1 if enabled else 0, route_id),
    )
    if cur.rowcount == 0:
        raise NotFound(f"路線 {route_id} 尚未綁定臺北市公車自動蒐集")
    return get_route_live_status(conn, route_id)


def get_route_live_status(conn, route_id: str) -> dict[str, Any]:
    today = service_date_of(now_tw())
    c_col, c_live, c_stops, c_today = batch_queries(conn, [
        ("SELECT * FROM collector_sources WHERE route_id = ?", (route_id,)),
        ("SELECT bus_id, service_date, trip_id, started_at, updated_at, last_seq, last_stop_name, "
         "last_onboard, last_level, car_on_stop, stops_json "
         "FROM live_trips WHERE route_id = ? ORDER BY last_seq DESC, updated_at DESC", (route_id,)),
        ("SELECT COUNT(*) FROM stops WHERE route_id = ?", (route_id,)),
        ("SELECT COUNT(DISTINCT trip_id) FROM records WHERE route_id = ? AND service_date = ? AND source = 'taipei_live'",
         (route_id, today)),
    ])
    col = c_col.fetchone()
    if col is None:
        return {"bound": False}
    live_rows = c_live.fetchall()
    n_stops = c_stops.fetchone()[0]
    today_trips = c_today.fetchone()[0]
    buses = []
    for r in live_rows:
        stops_map = json.loads(r["stops_json"])
        lvl = int(r["last_level"])
        buses.append({
            "bus_id": r["bus_id"],
            "trip_id": r["trip_id"],
            "last_seq": r["last_seq"],
            "total_stops": n_stops,
            "last_stop_name": r["last_stop_name"],
            "onboard": r["last_onboard"],
            "level": lvl,
            "level_label": LEVEL_LABELS.get(lvl, "舒適"),
            "car_on_stop": "進站" if r["car_on_stop"] == "1" else "離站",
            "observed_stops": len(stops_map),
            "updated_at": r["updated_at"][11:19],
        })
    return {
        "bound": True,
        "tp_route_id": col["tp_route_id"],
        "tp_route_name": col["tp_route_name"],
        "go_back": col["go_back"],
        "enabled": bool(col["enabled"]),
        "saved_trips_total": col["saved_trips"],
        "saved_trips_today": today_trips,
        "last_trip_at": col["last_trip_at"],
        "live_buses": buses,
    }


class BusCollector:
    """背景自動蒐集器（內嵌於 FastAPI 生命週期，每 20 秒輪詢一次）"""

    def __init__(self) -> None:
        self.interval_sec = max(10, int(os.environ.get("COLLECTOR_INTERVAL_SEC") or 20))
        self.enabled_env = os.environ.get("COLLECTOR_ENABLED", "1").strip().lower() not in ("0", "false", "no")
        self._task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None
        self._poll_lock = threading.Lock()
        self.state: str = "stopped"
        self.last_poll_at: str | None = None
        self.last_error: str | None = None
        self.poll_count: int = 0

    def status_dict(self, conn) -> dict[str, Any]:
        today = service_date_of(now_tw())
        row = conn.execute("""
            SELECT
              (SELECT COUNT(*) FROM collector_sources WHERE enabled = 1) AS enabled_routes,
              (SELECT COUNT(*) FROM collector_sources) AS total_sources,
              (SELECT COUNT(*) FROM live_trips) AS active_buses,
              (SELECT COUNT(DISTINCT route_id || ':' || trip_id) FROM records
               WHERE service_date = ? AND source = 'taipei_live') AS saved_today
        """, (today,)).fetchone()
        enabled_routes = row["enabled_routes"]
        total_sources = row["total_sources"]
        active_buses = row["active_buses"]
        saved_today = row["saved_today"]
        state = self.state
        if not self.enabled_env:
            state = "disabled"
        elif is_quiet_hours():
            state = "sleeping"
        elif enabled_routes == 0:
            state = "idle"
        return {
            "state": state,
            "db_mode": db_mode(),
            "interval_sec": self.interval_sec,
            "enabled_routes": enabled_routes,
            "total_bound_routes": total_sources,
            "active_buses": active_buses,
            "saved_trips_today": saved_today,
            "last_poll_at": self.last_poll_at,
            "last_error": self.last_error,
            "poll_count": self.poll_count,
        }

    def poll_sync(self, force_fetch: bool = False) -> dict[str, Any]:
        """單輪同步抓取與處理（於執行緒池執行，不阻塞非同步事件迴圈）"""
        if not self._poll_lock.acquire(blocking=False):
            return {"skipped": "already_polling"}
        try:
            now = now_tw()
            conn = get_conn()
            try:
                sources = conn.execute("SELECT * FROM collector_sources WHERE enabled = 1").fetchall()
                if not sources:
                    self.state = "idle"
                    return {"state": "idle", "saved_trips": 0}

                if is_quiet_hours(now) and not force_fetch:
                    self.state = "sleeping"
                    self._flush_stale_only(conn, sources, now)
                    return {"state": "sleeping", "saved_trips": 0}

                events = get_live_seat_events(force=True)
                self.state = "running"
                self.last_poll_at = now.isoformat(timespec="seconds")
                self.poll_count += 1
                self.last_error = None

                saved = self._process_events(conn, sources, events, now)
                return {"state": "running", "saved_trips": saved, "events_total": len(events)}
            finally:
                conn.close()
        except Exception as e:
            self.last_error = str(e)
            return {"state": "error", "error": str(e)}
        finally:
            self._poll_lock.release()

    def _load_route_context(self, conn, route_id: str, tp_route_id: str, go_back: str) -> dict[str, Any] | None:
        c_r, c_s = batch_queries(conn, [
            ("SELECT direction, one_way_minutes FROM routes WHERE route_id = ?", (route_id,)),
            ("SELECT seq, stop_id, stop_name FROM stops WHERE route_id = ? ORDER BY seq", (route_id,)),
        ])
        r = c_r.fetchone()
        if r is None:
            return None
        stop_rows = c_s.fetchall()
        if len(stop_rows) < 2:
            return None
        stop_list = [dict(s) for s in stop_rows]
        stop_id_to_seq = {s["stop_id"]: (s["seq"], s["stop_name"]) for s in stop_list}
        # 若為聯營路線，補入同站序別名代碼對照
        if _catalog_cache["alias_to_seq"]:
            seq_to_name = {s["seq"]: s["stop_name"] for s in stop_list}
            for alias_sid, seq in _catalog_cache["alias_to_seq"].get((tp_route_id, go_back), {}).items():
                if alias_sid not in stop_id_to_seq and seq in seq_to_name:
                    stop_id_to_seq[alias_sid] = (seq, seq_to_name[seq])
        return {
            "direction": r["direction"],
            "one_way_minutes": int(r["one_way_minutes"]),
            "stop_list": stop_list,
            "stop_id_to_seq": stop_id_to_seq,
            "n_stops": len(stop_list),
        }

    def _save_trip_if_complete(self, conn, route_id: str, ctx: dict[str, Any], trip: dict[str, Any],
                               touched_forecasts: set[tuple[str, str]] | None = None) -> bool:
        rows = _finalize_trip_rows(
            route_id=route_id,
            direction=ctx["direction"],
            stop_list=ctx["stop_list"],
            service_date=trip["service_date"],
            trip_id=trip["trip_id"],
            stops_obs=trip["stops"],
        )
        if not rows:
            return False
        res = import_rows(conn, route_id, rows, invalidate_forecast=False)
        if res["accepted_trips"] > 0:
            conn.execute(
                "UPDATE collector_sources SET saved_trips = saved_trips + 1, last_trip_at = ? WHERE route_id = ?",
                (now_tw().strftime("%Y-%m-%d %H:%M:%S"), route_id),
            )
            if touched_forecasts is not None:
                touched_forecasts.add((route_id, day_type_of(date.fromisoformat(trip["service_date"]))))
            return True
        return False

    def _flush_stale_only(self, conn, sources: list[Any], now: datetime) -> int:
        saved = 0
        touched: set[tuple[str, str]] = set()
        with conn:
            for src in sources:
                route_id = src["route_id"]
                ctx = self._load_route_context(conn, route_id, src["tp_route_id"], src["go_back"])
                if not ctx:
                    continue
                for r in conn.execute("SELECT * FROM live_trips WHERE route_id = ?", (route_id,)).fetchall():
                    upd = datetime.fromisoformat(r["updated_at"])
                    if (now - upd) >= timedelta(minutes=TRIP_STALE_MIN):
                        trip = {
                            "service_date": r["service_date"],
                            "trip_id": r["trip_id"],
                            "stops": json.loads(r["stops_json"]),
                        }
                        if self._save_trip_if_complete(conn, route_id, ctx, trip, touched):
                            saved += 1
                        conn.execute("DELETE FROM live_trips WHERE route_id = ? AND bus_id = ?", (route_id, r["bus_id"]))
        with conn:
            for rid, dt in touched:
                mark_dirty(conn, rid, dt)
        # 夜間收班時段：把白天累積待重算的預測一次算完，隔天開頁面直接讀快取
        refresh_dirty(conn)
        return saved

    def _process_events(self, conn, sources: list[Any], events: list[dict[str, Any]], now: datetime) -> int:
        saved_count = 0
        touched: set[tuple[str, str]] = set()
        # 依路線索引啟用的監聽設定
        contexts: dict[str, dict[str, Any]] = {}
        match_lookup: dict[tuple[str, str], list[str]] = defaultdict(list)
        for src in sources:
            rid = src["route_id"]
            ctx = self._load_route_context(conn, rid, src["tp_route_id"], src["go_back"])
            if not ctx:
                continue
            contexts[rid] = ctx
            for mid in json.loads(src["tp_match_ids"]):
                match_lookup[(str(mid), str(src["go_back"]))].append(rid)

        if not contexts:
            return 0

        # 單趟查詢載入所有監聽路線目前進行中的班次
        active: dict[tuple[str, str], dict[str, Any]] = {}
        marks = ",".join("?" * len(contexts))
        for r in conn.execute(f"SELECT * FROM live_trips WHERE route_id IN ({marks})", tuple(contexts.keys())).fetchall():
            rid = r["route_id"]
            active[(rid, r["bus_id"])] = {
                "route_id": rid,
                "bus_id": r["bus_id"],
                "service_date": r["service_date"],
                "trip_id": r["trip_id"],
                "started_at": r["started_at"],
                "updated_at": r["updated_at"],
                "last_seq": int(r["last_seq"]),
                "last_stop_name": r["last_stop_name"],
                "last_onboard": int(r["last_onboard"]),
                "last_level": int(r["last_level"]),
                "car_on_stop": r["car_on_stop"],
                "stops": json.loads(r["stops_json"]),
                "dirty": False,
            }

        to_delete: set[tuple[str, str]] = set()

        with conn:
            for ev in events:
                bus_id = str(ev.get("BusID", "")).strip()
                m_id = str(ev.get("RouteID", "")).strip()
                gb = str(ev.get("GoBack", "")).strip()
                stop_id = str(ev.get("StopID", "")).strip()
                if not bus_id or not m_id or gb not in ("0", "1"):
                    continue

                target_routes = match_lookup.get((m_id, gb))
                if not target_routes:
                    continue

                # 若車輛剛切換成收班／非營運狀態，將既有進行中班次結算
                if str(ev.get("DutyStatus", "")) == "2" or str(ev.get("BusStatus", "")) != "0":
                    for rid in target_routes:
                        key = (rid, bus_id)
                        if key in active:
                            if self._save_trip_if_complete(conn, rid, contexts[rid], active[key], touched):
                                saved_count += 1
                            del active[key]
                            to_delete.add(key)
                    continue

                if not _valid_seat_event(ev):
                    continue
                dt = _parse_data_time(ev.get("DataTime"))
                if dt is None or (now - dt) > timedelta(minutes=20):
                    continue

                onboard = max(0, int(ev["RemainingNum"]))
                level = max(0, int(ev["Level"]))
                car_on_stop = "1" if str(ev.get("CarOnStop", "")) == "1" else "0"

                for rid in target_routes:
                    ctx = contexts[rid]
                    hit = ctx["stop_id_to_seq"].get(stop_id)
                    if not hit:
                        continue
                    seq, stop_name = hit
                    key = (rid, bus_id)
                    trip = active.get(key)

                    # 判斷是否已開啟新的一趟（站序明顯折返，或與上一筆間隔過久）
                    if trip is not None:
                        prev_dt = datetime.fromisoformat(trip["updated_at"])
                        gap_limit = timedelta(minutes=max(NEW_TRIP_GAP_MIN, ctx["one_way_minutes"] + 10))
                        if seq < trip["last_seq"] - 2 or (dt - prev_dt) > gap_limit:
                            if self._save_trip_if_complete(conn, rid, ctx, trip, touched):
                                saved_count += 1
                            trip = None
                            to_delete.add(key)

                    iso_now = dt.isoformat(timespec="seconds")
                    if trip is None:
                        clean_bus = re.sub(r"[^A-Za-z0-9]", "", bus_id) or "BUS"
                        trip = {
                            "route_id": rid,
                            "bus_id": bus_id,
                            "service_date": service_date_of(dt),
                            "trip_id": f"{clean_bus}_{dt.strftime('%H%M')}",
                            "started_at": iso_now,
                            "updated_at": iso_now,
                            "last_seq": seq,
                            "last_stop_name": stop_name,
                            "last_onboard": onboard,
                            "last_level": level,
                            "car_on_stop": car_on_stop,
                            "stops": {
                                str(seq): {"arrival": iso_now, "onboard": onboard, "car_on_stop": car_on_stop}
                            },
                            "dirty": True,
                        }
                        active[key] = trip
                        to_delete.discard(key)
                    else:
                        s_key = str(seq)
                        existing = trip["stops"].get(s_key)
                        changed = (
                            trip["last_seq"] != seq
                            or trip["last_onboard"] != onboard
                            or trip["car_on_stop"] != car_on_stop
                            or existing is None
                        )
                        if existing is None:
                            trip["stops"][s_key] = {"arrival": iso_now, "onboard": onboard, "car_on_stop": car_on_stop}
                        else:
                            # 離站（CarOnStop=0）反映上下客完成後的真實車上人數，優先更新
                            if car_on_stop == "0" or existing.get("car_on_stop") == "1":
                                existing["onboard"] = onboard
                                existing["car_on_stop"] = car_on_stop
                        if seq >= trip["last_seq"]:
                            trip["last_seq"] = seq
                            trip["last_stop_name"] = stop_name
                        trip["last_onboard"] = onboard
                        trip["last_level"] = level
                        trip["car_on_stop"] = car_on_stop
                        if dt > datetime.fromisoformat(trip["updated_at"]):
                            trip["updated_at"] = iso_now
                        if changed:
                            trip["dirty"] = True

                    # 抵達終點站且離站 -> 立即完跑入庫
                    if seq == ctx["n_stops"] and car_on_stop == "0":
                        if self._save_trip_if_complete(conn, rid, ctx, trip, touched):
                            saved_count += 1
                        del active[key]
                        to_delete.add(key)

            # 檢查逾時未更新的班次（例如抵達終點後車機直接切換為返程 GoBack）
            for key, trip in list(active.items()):
                upd = datetime.fromisoformat(trip["updated_at"])
                if (now - upd) >= timedelta(minutes=TRIP_STALE_MIN):
                    rid = trip["route_id"]
                    if self._save_trip_if_complete(conn, rid, contexts[rid], trip, touched):
                        saved_count += 1
                    del active[key]
                    to_delete.add(key)

            for rid, bus_id in to_delete:
                conn.execute("DELETE FROM live_trips WHERE route_id = ? AND bus_id = ?", (rid, bus_id))

            dirty_rows = [
                (
                    t["route_id"], t["bus_id"], t["service_date"], t["trip_id"],
                    t["started_at"], t["updated_at"], t["last_seq"], t["last_stop_name"],
                    t["last_onboard"], t["last_level"], t["car_on_stop"],
                    json.dumps(t["stops"], ensure_ascii=False),
                )
                for t in active.values() if t["dirty"]
            ]
            if dirty_rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO live_trips (route_id, bus_id, service_date, trip_id, "
                    "started_at, updated_at, last_seq, last_stop_name, last_onboard, last_level, "
                    "car_on_stop, stops_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    dirty_rows,
                )

        # 有新班次入庫時只標記「待重算」：重算整條路線很耗 Turso 讀寫額度，
        # 改成有人開頁面且距上次計算滿 60 分鐘、或夜間收班時才重算
        with conn:
            for rid, dt_type in touched:
                mark_dirty(conn, rid, dt_type)

        return saved_count

    async def _loop(self) -> None:
        assert self._stop_event is not None
        # 啟動後稍微延遲 2 秒再開始首輪輪詢，讓伺服器快速完成開機
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=2.0)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            await asyncio.to_thread(self.poll_sync, False)
            wait_sec = 60 if is_quiet_hours() else self.interval_sec
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_sec)
            except asyncio.TimeoutError:
                pass

    def start(self) -> None:
        if not self.enabled_env or self._task is not None:
            return
        self._stop_event = asyncio.Event()
        self.state = "starting"
        self._task = asyncio.create_task(self._loop(), name="taipei-bus-collector")

    async def stop(self) -> None:
        if self._task is None or self._stop_event is None:
            return
        self._stop_event.set()
        try:
            await asyncio.wait_for(self._task, timeout=5.0)
        except Exception:
            self._task.cancel()
        self._task = None
        self.state = "stopped"


collector = BusCollector()
