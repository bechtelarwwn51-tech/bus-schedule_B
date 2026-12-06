"""公車週期性排班推薦系統：API、背景蒐集排程與網頁伺服器

啟動：.venv\\Scripts\\python -m uvicorn backend.main:app --reload
網頁：http://localhost:8000      API 說明：http://localhost:8000/docs
"""
import threading
import urllib.error
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import auth, demo, forecast, importer, repo, schedule, taipei_bus
from .db import TursoError, db_mode, get_conn, init_db
from .models import Route, RouteParams


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    taipei_bus.collector.start()
    try:
        yield
    finally:
        await taipei_bus.collector.stop()


app = FastAPI(title="公車週期性排班推薦系統", version="1.2", lifespan=lifespan)


@app.middleware("http")
async def no_stale_static_cache(request: Request, call_next):
    response = await call_next(request)
    p = request.url.path
    if p == "/" or p.endswith((".html", ".js", ".css")):
        response.headers["Cache-Control"] = "no-cache"
    return response

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
DAY_TYPE = Query("weekday", pattern="^(weekday|saturday|sunday)$", description="weekday／saturday／sunday")


def run(fn, *args, **kwargs):
    """執行寫入／交易型資料庫動作，成功自動 commit、失敗自動 rollback"""
    conn = get_conn(readonly=False)
    try:
        with conn:
            return fn(conn, *args, **kwargs)
    except repo.NotFound as e:
        raise HTTPException(404, str(e))
    except repo.Conflict as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except TursoError as e:
        raise HTTPException(503, f"雲端資料庫連線異常：{e}")
    finally:
        conn.close()


def run_ro(fn, *args, **kwargs):
    """執行查詢型資料庫動作（免開交易，省去 BEGIN/COMMIT 往返延遲）"""
    conn = get_conn(readonly=True)
    try:
        return fn(conn, *args, **kwargs)
    except repo.NotFound as e:
        raise HTTPException(404, str(e))
    except repo.Conflict as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except TursoError as e:
        raise HTTPException(503, f"雲端資料庫連線異常：{e}")
    finally:
        conn.close()


# ---------- 系統與管理保護鎖 ----------

@app.get("/api/health", tags=["系統"])
def health():
    return {"status": "ok", "db_mode": db_mode(), "collector_state": taipei_bus.collector.state}


@app.get("/api/auth/status", tags=["系統"])
def auth_status(
    x_admin_password: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    protected = auth.is_protected()
    token = auth.extract_password(x_admin_password, authorization)
    return {"protected": protected, "unlocked": auth.check_token(token)}


class VerifyPasswordBody(BaseModel):
    password: str = ""


@app.post("/api/auth/verify", tags=["系統"])
def auth_verify(body: VerifyPasswordBody):
    if not auth.check_token(body.password):
        raise HTTPException(401, "管理密碼錯誤")
    return {"ok": True, "protected": auth.is_protected()}


# ---------- 1.0 管理路線 ----------

@app.get("/api/routes", tags=["1.0 管理路線"])
def list_routes():
    return run_ro(repo.list_routes)


@app.post("/api/routes", status_code=201, dependencies=[Depends(auth.require_admin)], tags=["1.0 管理路線"])
def create_route(route: Route):
    run(repo.create_route, route)
    if route.collector and route.collector.enabled:
        threading.Thread(target=taipei_bus.collector.poll_sync, args=(False,), daemon=True).start()
    return {"message": f"已新增路線 {route.route_id}", "route_id": route.route_id, "stop_count": len(route.stops)}


@app.get("/api/routes/{route_id}", tags=["1.0 管理路線"])
def get_route(route_id: str):
    return run_ro(repo.get_route, route_id)


@app.patch("/api/routes/{route_id}/params", dependencies=[Depends(auth.require_admin)], tags=["1.0 管理路線"])
def update_route_params(route_id: str, params: RouteParams):
    return run(repo.update_route_params, route_id, params)


@app.delete("/api/routes/{route_id}", dependencies=[Depends(auth.require_admin)], tags=["1.0 管理路線"])
def delete_route(route_id: str):
    run(repo.delete_route, route_id)
    return {"message": f"已刪除路線 {route_id}"}


# ---------- 臺北公車路線匯入與自動蒐集 ----------

@app.get("/api/taipei/routes", tags=["臺北公車即時蒐集"])
def search_taipei_routes(q: str = Query("", max_length=40), limit: int = Query(25, ge=1, le=80)):
    try:
        return taipei_bus.search_taipei_routes(q, limit)
    except urllib.error.URLError as e:
        raise HTTPException(502, f"暫時連不上臺北市公車開放資料伺服器：{e.reason}")
    except Exception as e:
        raise HTTPException(502, f"讀取臺北市公車資料失敗：{e}")


@app.get("/api/taipei/routes/{tp_route_id}", tags=["臺北公車即時蒐集"])
def taipei_route_template(tp_route_id: str, go_back: str = Query("0", pattern="^[01]$")):
    try:
        return taipei_bus.get_taipei_route_template(tp_route_id, go_back)
    except repo.NotFound as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except urllib.error.URLError as e:
        raise HTTPException(502, f"暫時連不上臺北市公車開放資料伺服器：{e.reason}")


@app.get("/api/collector/status", tags=["臺北公車即時蒐集"])
def collector_status():
    return run_ro(taipei_bus.collector.status_dict)


@app.post("/api/collector/poll", dependencies=[Depends(auth.require_admin)], tags=["臺北公車即時蒐集"])
def collector_poll_now():
    res = taipei_bus.collector.poll_sync(force_fetch=True)
    if res.get("state") == "error":
        raise HTTPException(502, f"即時抓取失敗：{res.get('error')}")
    return res


@app.get("/api/routes/{route_id}/live", tags=["臺北公車即時蒐集"])
def route_live_status(route_id: str):
    return run_ro(taipei_bus.get_route_live_status, route_id)


class CollectorToggleBody(BaseModel):
    enabled: bool


@app.post("/api/routes/{route_id}/collector", dependencies=[Depends(auth.require_admin)], tags=["臺北公車即時蒐集"])
def toggle_route_collector(route_id: str, body: CollectorToggleBody):
    out = run(taipei_bus.set_collector_enabled, route_id, body.enabled)
    if body.enabled:
        threading.Thread(target=taipei_bus.collector.poll_sync, args=(False,), daemon=True).start()
    return out


# ---------- 2.0 匯入與檢查上下車紀錄 ----------

@app.post("/api/routes/{route_id}/records/csv", dependencies=[Depends(auth.require_admin)],
          tags=["2.0 匯入上下車紀錄"],
          openapi_extra={"requestBody": {"content": {"text/csv": {"schema": {"type": "string"}}}}})
async def upload_records_csv(route_id: str, request: Request):
    """前端上傳 records.csv（請求內容直接放 CSV 文字）"""
    text = (await request.body()).decode("utf-8-sig", errors="replace")
    rows, missing = importer.parse_csv(text)
    if missing:
        raise HTTPException(400, f"CSV 缺少欄位：{', '.join(missing)}")
    res = run(importer.import_rows, route_id, rows)
    schedule.clear_cache(route_id)
    return res


@app.post("/api/v1/routes/{route_id}/records", dependencies=[Depends(auth.require_admin)],
          tags=["2.0 匯入上下車紀錄"])
def ingest_records(route_id: str, rows: list[dict[str, Any]] = Body(..., description="欄位與 records.csv 相同")):
    """給資料蒐集系統呼叫的 API：一次傳入多筆上下車紀錄（JSON 陣列）"""
    numbered = [(i, {k: ("" if v is None else str(v)) for k, v in r.items()}) for i, r in enumerate(rows, start=1)]
    res = run(importer.import_rows, route_id, numbered)
    schedule.clear_cache(route_id)
    return res


@app.get("/api/routes/{route_id}/records/summary", tags=["2.0 匯入上下車紀錄"])
def records_summary(route_id: str):
    return run_ro(importer.records_summary, route_id)


# ---------- 3.0 預測 ----------

@app.get("/api/routes/{route_id}/forecast", tags=["3.0 預測"])
def stop_forecast(route_id: str, stop_seq: int = Query(1, ge=1), day_type: str = DAY_TYPE):
    """單一站點各時段的預測上下車人數"""
    return run_ro(forecast.stop_curve, route_id, stop_seq, day_type)


# ---------- 4.0 排班區間 ----------

@app.get("/api/routes/{route_id}/interval", tags=["4.0 排班區間"])
def interval(route_id: str, day_type: str = DAY_TYPE, ref_date: str | None = Query(default=None)):
    """各時段的最短班距、最長班距、現行實際班距與推薦班距（可指定某一天 ref_date 或預設取時段平均）"""
    return run_ro(schedule.compute_interval, route_id, day_type, None, None, ref_date)


@app.get("/api/routes/{route_id}/overview", tags=["4.0 排班區間"])
def overview(route_id: str, day_type: str = DAY_TYPE):
    """排班對照：排班區間＋每一站的預測曲線，用同一條時間軸對照"""
    return run_ro(schedule.compute_overview, route_id, day_type)


# ---------- 5.0 排班方案與週期班表 ----------

@app.post("/api/routes/{route_id}/plans", status_code=201, dependencies=[Depends(auth.require_admin)],
          tags=["5.0 週期班表"])
def create_plan(route_id: str):
    """把平日、週六、週日三種排班建議存成一個方案（待審核）"""
    return run(schedule.create_plan, route_id)


@app.get("/api/routes/{route_id}/plans", tags=["5.0 週期班表"])
def list_plans(route_id: str):
    return run_ro(schedule.list_plans, route_id)


@app.post("/api/plans/{plan_id}/approve", dependencies=[Depends(auth.require_admin)], tags=["5.0 週期班表"])
def approve_plan(plan_id: int):
    return run(schedule.approve_plan, plan_id)


@app.get("/api/plans/{plan_id}/timetable", tags=["5.0 週期班表"])
def timetable(plan_id: int, day_type: str = DAY_TYPE):
    return run_ro(schedule.timetable, plan_id, day_type)


@app.get("/api/plans/{plan_id}/timetable.csv", tags=["5.0 週期班表"])
def timetable_csv(plan_id: int, day_type: str = DAY_TYPE):
    text = run_ro(schedule.timetable_csv, plan_id, day_type)
    return Response(text, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="timetable_{plan_id}_{day_type}.csv"'})


# ---------- 範例資料 ----------

@app.post("/api/demo/load", dependencies=[Depends(auth.require_admin)], tags=["系統"])
def load_demo():
    """載入 sample_data 的範例路線與假資料（會覆蓋同代碼的路線）"""
    return run(demo.load_samples)


# 網頁前端（放最後，才不會蓋掉 /api）
app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
