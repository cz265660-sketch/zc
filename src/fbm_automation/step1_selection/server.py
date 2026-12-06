"""AMZ Watch 选品监控系统（Step 1）FastAPI 本地后端服务。"""

from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from fbm_automation.step1_selection.collector import ScanEngine
from fbm_automation.step1_selection.db import WatchDatabase

# 确保 Windows 下使用 ProactorEventLoop 以支持 Playwright 启动本地 Chrome 子进程
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("amz_watch.server")

WEB_DIR = Path(__file__).resolve().parent / "web"

db = WatchDatabase()
engine = ScanEngine(db=db)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    added = db.seed_from_txt()
    if added > 0:
        logger.info("启动自动从 seller_ids.txt 导入了 %d 个新卖家记号", added)
    engine.start_auto_scheduler()
    yield
    await engine.shutdown()


app = FastAPI(
    title="AMZ Watch · 选品监控系统",
    version="0.1.0",
    lifespan=lifespan,
)


# -------------------- 请求模型 --------------------


class ImportStoresReq(BaseModel):
    raw_text: str
    is_seed: bool = False


class ToggleStoreReq(BaseModel):
    enabled: bool


class StartScanReq(BaseModel):
    mode: str = "unscanned_today"  # unscanned_today | all_enabled | range | single | details_only
    start_id: int | None = None
    end_id: int | None = None
    store_id: int | None = None


class UpdateSettingsReq(BaseModel):
    settings: dict[str, Any]


# -------------------- 路由接口 --------------------


@app.get("/", include_in_schema=False)
async def serve_dashboard() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/dashboard")
async def api_dashboard() -> dict[str, Any]:
    return {
        "overview": db.get_dashboard_overview(),
        "engine": engine.get_status(),
    }


@app.get("/api/arrivals")
async def api_arrivals(
    date: str = Query(default=""),
    seller_id: str = Query(default=""),
    keyword: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=100),
) -> dict[str, Any]:
    return db.query_new_arrivals(
        target_date=date or None,
        seller_id=seller_id,
        keyword=keyword,
        page=page,
        page_size=page_size,
    )


@app.get("/api/stores")
async def api_list_stores(only_seeds: bool = Query(default=False)) -> dict[str, Any]:
    items = db.list_stores(only_seeds=only_seeds)
    return {"total": len(items), "items": items}


@app.post("/api/stores/import")
async def api_import_stores(req: ImportStoresReq) -> dict[str, Any]:
    lines = [
        part.strip()
        for line in (req.raw_text or "").splitlines()
        for part in line.replace(",", " ").split()
        if part.strip()
    ]
    # 若用户输入包含完整 URL，则按行保留以便解析 query 参数
    if "http" in (req.raw_text or "").lower():
        lines = [ln.strip() for ln in req.raw_text.splitlines() if ln.strip()]

    if not lines:
        raise HTTPException(status_code=400, detail="请输入有效的卖家记号或美国站店铺链接")
    res = db.import_sellers(
        lines,
        source="manual",
        is_seed=req.is_seed,
        skip_deleted=False,
    )
    return {"ok": True, **res}


@app.post("/api/stores/reload-seeds")
async def api_reload_seeds() -> dict[str, Any]:
    added = db.seed_from_txt()
    return {"ok": True, "added": added}


@app.post("/api/stores/{store_id}/toggle")
async def api_toggle_store(store_id: int, req: ToggleStoreReq) -> dict[str, Any]:
    ok = db.toggle_store(store_id, req.enabled)
    if not ok:
        raise HTTPException(status_code=404, detail="店铺不存在")
    return {"ok": True}


@app.delete("/api/stores/{store_id}")
async def api_delete_store(store_id: int) -> dict[str, Any]:
    ok = db.delete_store(store_id)
    if not ok:
        raise HTTPException(status_code=404, detail="店铺不存在")
    return {"ok": True}


@app.post("/api/stores/{store_id}/open")
async def api_open_store(store_id: int) -> dict[str, Any]:
    try:
        info = await engine.open_store_manually(store_id)
        return {"ok": True, **info}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/scan/start")
async def api_start_scan(req: StartScanReq) -> dict[str, Any]:
    if engine.get_status()["running"]:
        raise HTTPException(status_code=409, detail="当前已有采集任务正在运行中")

    if req.mode == "details_only":
        started = engine.trigger_detail_enrichment_only()
        return {"ok": started, "count": len(db.get_pending_detail_arrivals())}

    if req.mode == "single":
        if not req.store_id:
            raise HTTPException(status_code=400, detail="缺少 store_id")
        st = db.get_store_by_id(req.store_id)
        if not st:
            raise HTTPException(status_code=404, detail="未找到指定店铺")
        stores = [st]
    elif req.mode == "range":
        stores = db.get_stores_for_scan(
            start_id=req.start_id,
            end_id=req.end_id,
            skip_scanned_today=False,
        )
    elif req.mode == "all_enabled":
        stores = db.get_stores_for_scan(skip_scanned_today=False)
    else:
        # 默认断点续扫今日尚未扫描的启用店铺；若今日全部扫完则提示或补抓详情
        stores = db.get_stores_for_scan(skip_scanned_today=True)
        if not stores:
            pending_details = db.get_pending_detail_arrivals()
            if pending_details:
                started = engine.trigger_detail_enrichment_only()
                return {
                    "ok": started,
                    "count": 0,
                    "message": f"今日启用店铺均已扫描完毕，开始补抓 {len(pending_details)} 款新品详情",
                }
            raise HTTPException(
                status_code=400,
                detail="今日所有启用店铺均已扫描完毕（如需强制重扫可在店铺管理使用按范围扫描或单独扫描）",
            )

    if not stores:
        raise HTTPException(status_code=400, detail="所选范围内没有已启用的店铺")

    started = engine.trigger_store_scan(stores=stores, task_type="manual", run_tier2_after=True)
    return {"ok": started, "count": len(stores)}


@app.post("/api/scan/stop")
async def api_stop_scan() -> dict[str, Any]:
    stopped = engine.request_stop()
    return {"ok": stopped}


@app.get("/api/logs")
async def api_logs(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
    return {"items": db.list_scan_logs(limit=limit)}


@app.get("/api/anomalies")
async def api_anomalies() -> dict[str, Any]:
    return {"items": db.list_anomalies(include_resolved=False)}


@app.post("/api/anomalies/{anomaly_id}/resolve")
async def api_resolve_anomaly(anomaly_id: int) -> dict[str, Any]:
    ok = db.resolve_anomaly(anomaly_id)
    if not ok:
        raise HTTPException(status_code=404, detail="异常记录不存在")
    return {"ok": True}


@app.get("/api/settings")
async def api_get_settings() -> dict[str, Any]:
    return {"settings": db.get_settings()}


@app.post("/api/settings")
async def api_save_settings(req: UpdateSettingsReq) -> dict[str, Any]:
    updated = db.update_settings(req.settings)
    return {"ok": True, "settings": updated}


def run_server(host: str = "127.0.0.1", port: int = 8765) -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    config = uvicorn.Config(app=app, host=host, port=port, loop="asyncio", log_level="info")
    server = uvicorn.Server(config)
    asyncio.run(server.serve())


if __name__ == "__main__":
    run_server()
