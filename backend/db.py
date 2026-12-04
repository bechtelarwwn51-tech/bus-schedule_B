"""資料庫連線與資料表（DFD 的 D1～D4 ＋ 臺北公車即時蒐集設定）

支援雙模式：
- 雲端模式：設定 TURSO_DATABASE_URL（與 TURSO_AUTH_TOKEN）時，透過 Turso Hrana v2 HTTP API 連線
- 本機模式：未設定時，自動使用本機 SQLite（data/bus.db 或 DB_PATH 環境變數）
"""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable

ROOT_DIR = Path(__file__).resolve().parent.parent


def load_dotenv() -> None:
    """讀取專案根目錄的 .env（若存在且環境變數尚未設定）"""
    env_file = ROOT_DIR / ".env"
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip("'\"")
        if k and k not in os.environ:
            os.environ[k] = v


load_dotenv()

DB_PATH = Path(os.environ.get("DB_PATH") or (ROOT_DIR / "data" / "bus.db"))


class TursoError(RuntimeError):
    pass


class TursoRow:
    """相容 sqlite3.Row：同時支援 row['col']、row[0] 與 dict(row)"""

    __slots__ = ("_cols", "_values", "_map")

    def __init__(self, cols: list[str], values: tuple[Any, ...]):
        self._cols = cols
        self._values = values
        self._map = dict(zip(cols, values))

    def __getitem__(self, key: int | str | slice) -> Any:
        if isinstance(key, str):
            return self._map[key]
        return self._values[key]

    def __len__(self) -> int:
        return len(self._values)

    def __iter__(self):
        return iter(self._values)

    def keys(self) -> list[str]:
        return list(self._cols)


class TursoCursor:
    def __init__(self, rows: list[TursoRow], rowcount: int = 0, lastrowid: int | None = None):
        self._rows = rows
        self._idx = 0
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    def fetchone(self) -> TursoRow | None:
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    def fetchall(self) -> list[TursoRow]:
        if self._idx == 0:
            self._idx = len(self._rows)
            return list(self._rows)
        rest = self._rows[self._idx:]
        self._idx = len(self._rows)
        return rest

    def __iter__(self):
        while (r := self.fetchone()) is not None:
            yield r


def _encode_arg(v: Any) -> dict[str, Any]:
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        return {"type": "integer", "value": "1" if v else "0"}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {"type": "blob", "base64": base64.b64encode(bytes(v)).decode("ascii")}
    return {"type": "text", "value": str(v)}


def _decode_cell(cell: dict[str, Any]) -> Any:
    t = cell.get("type")
    if t == "null" or t is None:
        return None
    if t == "integer":
        return int(cell["value"])
    if t == "float":
        return float(cell["value"])
    if t == "blob":
        return base64.b64decode(cell.get("base64", ""))
    return str(cell.get("value", ""))


def _normalize_turso_url(raw_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    if url.startswith("libsql://"):
        url = "https://" + url[len("libsql://"):]
    elif url.startswith("wss://"):
        url = "https://" + url[len("wss://"):]
    elif url.startswith("ws://"):
        url = "http://" + url[len("ws://"):]
    return url


def _split_sql_script(script: str) -> list[str]:
    """切分不含內嵌分號的 DDL 腳本"""
    lines = []
    for line in script.splitlines():
        code = line.split("--", 1)[0].strip()
        if code:
            lines.append(code)
    joined = "\n".join(lines)
    return [stmt.strip() for stmt in joined.split(";") if stmt.strip()]


class TursoConnection:
    """透過 Turso Hrana v2 `/v2/pipeline` 提供與 sqlite3.Connection 一致的介面"""

    BATCH_SIZE = 200

    def __init__(self, base_url: str, auth_token: str = ""):
        self._base_url = _normalize_turso_url(base_url)
        self._auth_token = auth_token.strip()
        self._baton: str | None = None
        self._closed = False
        self._in_tx = False
        self._fk_enabled = False

    def _send(self, requests_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self._closed:
            raise TursoError("連線已關閉")
        payload: dict[str, Any] = {"requests": requests_list}
        if self._baton:
            payload["baton"] = self._baton
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._auth_token:
            headers["Authorization"] = f"Bearer {self._auth_token}"
        req = urllib.request.Request(f"{self._base_url}/v2/pipeline", data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise TursoError(f"Turso HTTP {e.code}：{detail}") from e
        except urllib.error.URLError as e:
            raise TursoError(f"無法連線至 Turso：{e.reason}") from e

        self._baton = data.get("baton")
        if data.get("base_url"):
            self._base_url = _normalize_turso_url(data["base_url"])

        results = data.get("results") or []
        for item in results:
            if item.get("type") == "error":
                err = item.get("error") or {}
                raise TursoError(err.get("message") or str(err))
        return results

    def _ensure_fk(self) -> list[dict[str, Any]]:
        if not self._fk_enabled:
            self._fk_enabled = True
            return [{"type": "execute", "stmt": {"sql": "PRAGMA foreign_keys = ON"}}]
        return []

    @staticmethod
    def _parse_exec_result(item: dict[str, Any]) -> TursoCursor:
        res = (item.get("response") or {}).get("result") or {}
        cols = [c.get("name", "") for c in (res.get("cols") or [])]
        rows = [
            TursoRow(cols, tuple(_decode_cell(c) for c in raw_row))
            for raw_row in (res.get("rows") or [])
        ]
        rowcount = int(res.get("affected_row_count") or 0)
        lid = res.get("last_insert_rowid")
        lastrowid = int(lid) if lid is not None else None
        return TursoCursor(rows, rowcount=rowcount, lastrowid=lastrowid)

    def execute(self, sql: str, params: Iterable[Any] = ()) -> TursoCursor:
        stmt: dict[str, Any] = {"sql": sql}
        args = [_encode_arg(v) for v in params]
        if args:
            stmt["args"] = args
        reqs = self._ensure_fk() + [{"type": "execute", "stmt": stmt}]
        results = self._send(reqs)
        return self._parse_exec_result(results[-1])

    def executemany(self, sql: str, seq_of_params: Iterable[Iterable[Any]]) -> TursoCursor:
        items = list(seq_of_params)
        if not items:
            return TursoCursor([], 0, None)
        total_affected = 0
        last_id: int | None = None
        for i in range(0, len(items), self.BATCH_SIZE):
            chunk = items[i:i + self.BATCH_SIZE]
            reqs = self._ensure_fk() + [
                {"type": "execute", "stmt": {"sql": sql, "args": [_encode_arg(v) for v in p]}}
                for p in chunk
            ]
            results = self._send(reqs)
            exec_results = results[-len(chunk):]
            for r in exec_results:
                cur = self._parse_exec_result(r)
                total_affected += cur.rowcount
                if cur.lastrowid is not None:
                    last_id = cur.lastrowid
        return TursoCursor([], rowcount=total_affected, lastrowid=last_id)

    def executescript(self, script: str) -> None:
        stmts = _split_sql_script(script)
        if not stmts:
            return
        reqs = self._ensure_fk() + [{"type": "execute", "stmt": {"sql": s}} for s in stmts]
        self._send(reqs)

    def __enter__(self) -> TursoConnection:
        if not self._in_tx:
            self.execute("BEGIN")
            self._in_tx = True
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._in_tx:
            self._in_tx = False
            try:
                self.execute("ROLLBACK" if exc_type is not None else "COMMIT")
            except Exception:
                if exc_type is None:
                    raise
        return False

    def close(self) -> None:
        if self._closed:
            return
        try:
            if self._baton:
                self._send([{"type": "close"}])
        except Exception:
            pass
        finally:
            self._baton = None
            self._closed = True


def db_mode() -> str:
    return "turso" if os.environ.get("TURSO_DATABASE_URL", "").strip() else "sqlite"


def get_conn() -> sqlite3.Connection | TursoConnection:
    turso_url = os.environ.get("TURSO_DATABASE_URL", "").strip()
    if turso_url:
        token = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
        return TursoConnection(turso_url, token)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


SCHEMA = """
-- D1 路線資料
CREATE TABLE IF NOT EXISTS routes (
    route_id            TEXT PRIMARY KEY,
    route_name          TEXT NOT NULL,
    direction           TEXT NOT NULL,
    seat_capacity       INTEGER NOT NULL,
    fleet_size          INTEGER NOT NULL,
    one_way_minutes     INTEGER NOT NULL,
    layover_minutes     INTEGER NOT NULL,
    target_load_factor  REAL NOT NULL,
    max_headway_minutes INTEGER NOT NULL,
    created_at          TEXT NOT NULL DEFAULT (datetime('now', '+8 hours'))
);

CREATE TABLE IF NOT EXISTS stops (
    route_id  TEXT NOT NULL REFERENCES routes(route_id) ON DELETE CASCADE,
    seq       INTEGER NOT NULL,
    stop_id   TEXT NOT NULL,
    stop_name TEXT NOT NULL,
    PRIMARY KEY (route_id, seq)
);

-- D2 上下車紀錄
-- quality: 1=實際觀測/匯入、2=過站不停延續（納入預測）、0=缺站未觀測（存檔留底，排除於預測外）
CREATE TABLE IF NOT EXISTS records (
    route_id     TEXT NOT NULL REFERENCES routes(route_id) ON DELETE CASCADE,
    service_date TEXT NOT NULL,
    trip_id      TEXT NOT NULL,
    stop_seq     INTEGER NOT NULL,
    stop_id      TEXT NOT NULL,
    arrival_time TEXT NOT NULL,      -- 一律存成 +08:00 的 ISO 時間
    boarding     INTEGER NOT NULL,
    alighting    INTEGER NOT NULL,
    onboard      INTEGER NOT NULL,   -- 離開這站時的車上人數
    source       TEXT NOT NULL,
    quality      INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (route_id, service_date, trip_id, stop_seq)
);
CREATE INDEX IF NOT EXISTS idx_records_route_date ON records(route_id, service_date);

-- D3 預測結果（匯入新資料時清空，下次查詢時重算）
CREATE TABLE IF NOT EXISTS forecasts (
    route_id    TEXT NOT NULL REFERENCES routes(route_id) ON DELETE CASCADE,
    day_type    TEXT NOT NULL,
    stop_seq    INTEGER NOT NULL,
    slot        INTEGER NOT NULL,
    boarding    REAL NOT NULL,
    boarding_lo REAL NOT NULL,
    boarding_hi REAL NOT NULL,
    alighting   REAL NOT NULL,
    onboard     REAL NOT NULL,
    onboard_hi  REAL NOT NULL,
    PRIMARY KEY (route_id, day_type, stop_seq, slot)
);

CREATE TABLE IF NOT EXISTS forecast_meta (
    route_id    TEXT NOT NULL REFERENCES routes(route_id) ON DELETE CASCADE,
    day_type    TEXT NOT NULL,
    dates_used  TEXT NOT NULL,       -- JSON 陣列
    computed_at TEXT NOT NULL DEFAULT (datetime('now', '+8 hours')),
    PRIMARY KEY (route_id, day_type)
);

-- D4 排班方案
CREATE TABLE IF NOT EXISTS plans (
    plan_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    route_id    TEXT NOT NULL REFERENCES routes(route_id) ON DELETE CASCADE,
    status      TEXT NOT NULL DEFAULT '待審核',
    created_at  TEXT NOT NULL DEFAULT (datetime('now', '+8 hours')),
    approved_at TEXT,
    payload     TEXT NOT NULL        -- JSON：三種日期類型的排班區間與推薦班距
);

-- 臺北公車自動蒐集設定（重啟後自動恢復監聽）
CREATE TABLE IF NOT EXISTS collector_sources (
    route_id      TEXT PRIMARY KEY REFERENCES routes(route_id) ON DELETE CASCADE,
    tp_route_id   TEXT NOT NULL,
    tp_match_ids  TEXT NOT NULL,     -- JSON 陣列：Id 與所有 pathAttributeId
    tp_route_name TEXT NOT NULL,
    go_back       TEXT NOT NULL,     -- '0' 去程 / '1' 返程
    enabled       INTEGER NOT NULL DEFAULT 1,
    last_trip_at  TEXT,
    saved_trips   INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT (datetime('now', '+8 hours'))
);

-- 進行中班次暫存（Render 重啟時不丟失跑到一半的公車）
CREATE TABLE IF NOT EXISTS live_trips (
    route_id       TEXT NOT NULL REFERENCES routes(route_id) ON DELETE CASCADE,
    bus_id         TEXT NOT NULL,
    service_date   TEXT NOT NULL,
    trip_id        TEXT NOT NULL,
    started_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    last_seq       INTEGER NOT NULL,
    last_stop_name TEXT NOT NULL,
    last_onboard   INTEGER NOT NULL,
    last_level     INTEGER NOT NULL DEFAULT 0,
    car_on_stop    TEXT NOT NULL DEFAULT '0',
    stops_json     TEXT NOT NULL,
    PRIMARY KEY (route_id, bus_id)
);
"""


def init_db() -> None:
    conn = get_conn()
    try:
        with conn:
            conn.executescript(SCHEMA)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(records)").fetchall()}
            if "quality" not in cols:
                conn.execute("ALTER TABLE records ADD COLUMN quality INTEGER NOT NULL DEFAULT 1")
    finally:
        conn.close()
