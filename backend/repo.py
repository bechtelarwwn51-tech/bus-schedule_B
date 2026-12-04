"""路線資料的新增、查詢、刪除（DFD 1.0 管理路線）"""
import json

from .db import batch_queries
from .models import Route, RouteParams

PARAM_FIELDS = (
    "seat_capacity", "fleet_size", "one_way_minutes",
    "layover_minutes", "target_load_factor", "max_headway_minutes",
)


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


def create_route(conn, route: Route) -> None:
    if conn.execute("SELECT 1 FROM routes WHERE route_id = ?", (route.route_id,)).fetchone():
        raise Conflict(f"路線 {route.route_id} 已存在")
    p = route.params
    conn.execute(
        f"INSERT INTO routes (route_id, route_name, direction, {', '.join(PARAM_FIELDS)}) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (route.route_id, route.route_name, route.direction, *(getattr(p, f) for f in PARAM_FIELDS)),
    )
    conn.executemany(
        "INSERT INTO stops (route_id, seq, stop_id, stop_name) VALUES (?, ?, ?, ?)",
        [(route.route_id, s.seq, s.stop_id, s.stop_name) for s in sorted(route.stops, key=lambda s: s.seq)],
    )
    if route.collector:
        c = route.collector
        match_ids = sorted({c.tp_route_id, *(str(x) for x in c.tp_match_ids if str(x).strip())})
        conn.execute(
            "INSERT INTO collector_sources (route_id, tp_route_id, tp_match_ids, tp_route_name, go_back, enabled) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (route.route_id, c.tp_route_id, json.dumps(match_ids), c.tp_route_name, c.go_back, 1 if c.enabled else 0),
        )


def delete_route(conn, route_id: str) -> None:
    cur = conn.execute("DELETE FROM routes WHERE route_id = ?", (route_id,))
    if cur.rowcount == 0:
        raise NotFound(f"找不到路線 {route_id}")


def update_route_params(conn, route_id: str, params: RouteParams) -> dict:
    if conn.execute("SELECT 1 FROM routes WHERE route_id = ?", (route_id,)).fetchone() is None:
        raise NotFound(f"找不到路線 {route_id}")
    set_sql = ", ".join(f"{f} = ?" for f in PARAM_FIELDS)
    conn.execute(
        f"UPDATE routes SET {set_sql} WHERE route_id = ?",
        (*(getattr(params, f) for f in PARAM_FIELDS), route_id),
    )
    return get_route(conn, route_id)


def get_route(conn, route_id: str) -> dict:
    """回傳格式和 route.json 相同，若有綁定臺北公車蒐集會一併附上 collector 資訊（單趟批次查詢）"""
    c_route, c_stops, c_col = batch_queries(conn, [
        ("SELECT * FROM routes WHERE route_id = ?", (route_id,)),
        ("SELECT seq, stop_id, stop_name FROM stops WHERE route_id = ? ORDER BY seq", (route_id,)),
        ("SELECT tp_route_id, tp_match_ids, tp_route_name, go_back, enabled, last_trip_at, saved_trips "
         "FROM collector_sources WHERE route_id = ?", (route_id,)),
    ])
    r = c_route.fetchone()
    if r is None:
        raise NotFound(f"找不到路線 {route_id}")
    stops = c_stops.fetchall()
    col = c_col.fetchone()
    out = {
        "schema_version": "1.0",
        "route_id": r["route_id"],
        "route_name": r["route_name"],
        "direction": r["direction"],
        "stops": [dict(s) for s in stops],
        "params": {f: r[f] for f in PARAM_FIELDS},
        "created_at": r["created_at"],
        "collector": None,
    }
    if col is not None:
        out["collector"] = {
            "tp_route_id": col["tp_route_id"],
            "tp_match_ids": json.loads(col["tp_match_ids"]),
            "tp_route_name": col["tp_route_name"],
            "go_back": col["go_back"],
            "enabled": bool(col["enabled"]),
            "last_trip_at": col["last_trip_at"],
            "saved_trips": col["saved_trips"],
        }
    return out


def list_routes(conn) -> list[dict]:
    rows = conn.execute("""
        SELECT r.route_id, r.route_name, r.direction, r.created_at,
               (SELECT COUNT(*) FROM stops s WHERE s.route_id = r.route_id) AS stop_count,
               (SELECT COUNT(*) FROM records x WHERE x.route_id = r.route_id) AS record_count,
               (SELECT MIN(service_date) FROM records x WHERE x.route_id = r.route_id) AS first_date,
               (SELECT MAX(service_date) FROM records x WHERE x.route_id = r.route_id) AS last_date,
               (SELECT COUNT(*) FROM plans p WHERE p.route_id = r.route_id) AS plan_count,
               c.tp_route_name AS tp_route_name,
               c.enabled AS collector_enabled,
               (SELECT COUNT(*) FROM live_trips lt WHERE lt.route_id = r.route_id) AS live_bus_count
        FROM routes r
        LEFT JOIN collector_sources c ON c.route_id = r.route_id
        ORDER BY r.created_at, r.route_id
    """).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d["collector_enabled"] is not None:
            d["collector_enabled"] = bool(d["collector_enabled"])
        out.append(d)
    return out
