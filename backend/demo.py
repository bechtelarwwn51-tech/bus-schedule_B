"""載入 sample_data 裡的範例路線與假資料"""
import json
import sqlite3
from pathlib import Path

from .importer import import_rows, parse_csv
from .models import Route
from .repo import create_route

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "sample_data"


def load_samples(conn: sqlite3.Connection) -> list[dict]:
    results = []
    for route_file in sorted(SAMPLE_DIR.glob("route_*.json")):
        route = Route.model_validate(json.loads(route_file.read_text(encoding="utf-8")))
        conn.execute("DELETE FROM routes WHERE route_id = ?", (route.route_id,))   # 覆蓋同代碼的路線
        create_route(conn, route)
        records_file = SAMPLE_DIR / f"records_{route.route_id}.csv"
        imported = None
        if records_file.exists():
            rows, missing = parse_csv(records_file.read_text(encoding="utf-8-sig"))
            if not missing:
                imported = import_rows(conn, route.route_id, rows)
        results.append({"route_id": route.route_id, "route_name": route.route_name, "import": imported})
    return results
