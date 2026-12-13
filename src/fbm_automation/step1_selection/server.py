"""AMZ Watch 选品监控系统（Step 1）FastAPI 本地后端服务。"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from fbm_automation.config import PROJECT_ROOT
from fbm_automation.step1_selection.collector import ScanEngine
from fbm_automation.step1_selection.db import WatchDatabase


def _disable_windows_console_quick_edit() -> None:
    """禁用 Windows CMD/PowerShell 快速编辑模式，防止鼠标误点黑框导致 stdout 挂起卡死整个事件循环。"""
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        stdin_handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(stdin_handle, ctypes.byref(mode)):
            # 清除 ENABLE_QUICK_EDIT_MODE (0x0040)，保留 ENABLE_EXTENDED_FLAGS (0x0080)
            new_mode = (mode.value & ~0x0040) | 0x0080
            kernel32.SetConsoleMode(stdin_handle, new_mode)
    except Exception:
        pass


# 确保 Windows 下使用 ProactorEventLoop 以支持 Playwright 启动本地 Chrome 子进程
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    _disable_windows_console_quick_edit()

LOG_DIR = PROJECT_ROOT / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "amz_watch.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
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
    version="0.1.1",
    lifespan=lifespan,
)


# -------------------- 请求模型 --------------------


class ImportStoresReq(BaseModel):
    raw_text: str
    is_seed: bool = False
    first_scan_pick_top5: bool = True
    first_scan_top_new: int | None = None


class BatchDeleteSeenAsinsReq(BaseModel):
    asins: list[str] = []
    seller_id: str = ""


class ToggleStoreReq(BaseModel):
    enabled: bool


class SeedFlagReq(BaseModel):
    is_seed: bool


class FissionCheckReq(BaseModel):
    checked: bool


class StartScanReq(BaseModel):
    mode: str = "unscanned_today"  # unscanned_today | all_enabled | range | single | details_only
    start_id: int | None = None
    end_id: int | None = None
    store_id: int | None = None
    force_restart: bool = False


class StartFissionReq(BaseModel):
    products_per_seed: int = 3
    asins_per_product: int = 5


class UpdateSettingsReq(BaseModel):
    settings: dict[str, Any]


# -------------------- 路由接口 --------------------


@app.get("/", include_in_schema=False)
def serve_dashboard() -> HTMLResponse:
    html_content = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(
        content=html_content,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/dashboard")
def api_dashboard() -> dict[str, Any]:
    return {
        "overview": db.get_dashboard_overview(),
        "engine": engine.get_status(),
    }


@app.get("/api/arrivals")
def api_arrivals(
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
def api_list_stores(only_seeds: bool = Query(default=False)) -> dict[str, Any]:
    items = db.list_stores(only_seeds=only_seeds)
    return {"total": len(items), "items": items}


@app.post("/api/stores/import")
def api_import_stores(req: ImportStoresReq) -> dict[str, Any]:
    lines = [
        part.strip()
        for line in (req.raw_text or "").splitlines()
        for part in line.replace(",", " ").split()
        if part.strip()
    ]
    if "http" in (req.raw_text or "").lower():
        lines = [ln.strip() for ln in req.raw_text.splitlines() if ln.strip()]

    if not lines:
        raise HTTPException(status_code=400, detail="请输入有效的卖家记号或美国站店铺链接")
    top_new = (
        req.first_scan_top_new
        if req.first_scan_top_new is not None
        else (5 if req.first_scan_pick_top5 else 0)
    )
    res = db.import_sellers(
        lines,
        source="manual",
        is_seed=req.is_seed,
        skip_deleted=False,
        first_scan_top_new=top_new,
    )
    return {"ok": True, "first_scan_top_new": top_new, **res}


@app.post("/api/stores/reload-seeds")
def api_reload_seeds() -> dict[str, Any]:
    added = db.seed_from_txt()
    return {"ok": True, "added": added}


@app.post("/api/stores/{store_id}/toggle")
def api_toggle_store(store_id: int, req: ToggleStoreReq) -> dict[str, Any]:
    ok = db.toggle_store(store_id, req.enabled)
    if not ok:
        raise HTTPException(status_code=404, detail="店铺不存在")
    return {"ok": True}


@app.post("/api/stores/{store_id}/seed")
def api_set_store_seed(store_id: int, req: SeedFlagReq) -> dict[str, Any]:
    ok = db.set_store_seed(store_id, req.is_seed)
    if not ok:
        raise HTTPException(status_code=404, detail="店铺不存在")
    return {"ok": True}


@app.post("/api/stores/{store_id}/fission-check")
def api_set_fission_check(store_id: int, req: FissionCheckReq) -> dict[str, Any]:
    ok = db.set_fission_checked(store_id, req.checked)
    if not ok:
        raise HTTPException(status_code=404, detail="店铺不存在")
    return {"ok": True}


@app.post("/api/stores/{store_id}/restore")
def api_restore_store(store_id: int) -> dict[str, Any]:
    ok = db.restore_store_normal(store_id)
    if not ok:
        raise HTTPException(status_code=404, detail="店铺不存在")
    return {"ok": True}


@app.delete("/api/stores/{store_id}")
def api_delete_store(store_id: int) -> dict[str, Any]:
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
    if engine.get_status()["running"] and not req.force_restart:
        raise HTTPException(status_code=409, detail="当前已有任务正在运行中（如需强行切换请点停止或使用结束旧任务并扫描）")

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

    if req.force_restart:
        started = await engine.force_start_store_scan(
            stores=stores, task_type="manual", run_tier2_after=True
        )
    else:
        started = engine.trigger_store_scan(
            stores=stores, task_type="manual", run_tier2_after=True
        )
    return {"ok": started, "count": len(stores)}


@app.post("/api/fission/start")
async def api_start_fission(req: StartFissionReq) -> dict[str, Any]:
    if engine.get_status()["running"]:
        raise HTTPException(status_code=409, detail="当前单窗口正在执行其他任务，请先停止后再启动裂变")
    seeds = db.get_participating_seed_stores()
    if not seeds:
        raise HTTPException(status_code=400, detail="请先添加种子店铺并勾选「参与裂变」")

    p_cnt = max(1, min(10, req.products_per_seed))
    a_cnt = max(1, min(10, req.asins_per_product))
    started = engine.trigger_fission(
        seed_stores=seeds,
        products_per_seed=p_cnt,
        asins_per_product=a_cnt,
    )
    return {"ok": started, "seed_count": len(seeds)}


@app.get("/api/fission/results")
def api_fission_results(limit: int = Query(default=80, ge=1, le=300)) -> dict[str, Any]:
    return {"items": db.list_fission_results(limit=limit)}


@app.post("/api/scan/stop")
async def api_stop_scan() -> dict[str, Any]:
    stopped = engine.request_stop()
    return {"ok": stopped}


@app.get("/api/logs")
def api_logs(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
    return {"items": db.list_scan_logs(limit=limit)}


@app.get("/api/anomalies")
def api_anomalies() -> dict[str, Any]:
    return {"items": db.list_anomalies(include_resolved=False)}


@app.post("/api/anomalies/{anomaly_id}/resolve")
def api_resolve_anomaly(anomaly_id: int) -> dict[str, Any]:
    ok = db.resolve_anomaly(anomaly_id)
    if not ok:
        raise HTTPException(status_code=404, detail="异常记录不存在")
    return {"ok": True}


@app.get("/api/settings")
def api_get_settings() -> dict[str, Any]:
    return {"settings": db.get_settings()}


@app.post("/api/settings")
def api_save_settings(req: UpdateSettingsReq) -> dict[str, Any]:
    updated = db.update_settings(req.settings)
    return {"ok": True, "settings": updated}


@app.get("/api/seen-asins")
def api_list_seen_asins(
    keyword: str = Query(default=""),
    seller_id: str = Query(default=""),
    price_min: float | None = Query(default=None),
    price_max: float | None = Query(default=None),
    date_filter: str = Query(default="all"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=100),
) -> dict[str, Any]:
    return db.query_seen_asins(
        keyword=keyword,
        seller_id=seller_id,
        price_min=price_min,
        price_max=price_max,
        date_filter=date_filter,
        page=page,
        page_size=page_size,
    )


@app.delete("/api/seen-asins/{asin}")
def api_delete_seen_asin(asin: str) -> dict[str, Any]:
    deleted = db.delete_seen_asin(asin)
    if deleted == 0:
        raise HTTPException(status_code=404, detail="基准库中未找到该 ASIN")
    return {"ok": True, "deleted": deleted}


@app.post("/api/seen-asins/batch-delete")
def api_batch_delete_seen_asins(req: BatchDeleteSeenAsinsReq) -> dict[str, Any]:
    if not req.asins and not req.seller_id.strip():
        raise HTTPException(status_code=400, detail="请至少勾选一条 ASIN 或指定目标店铺")
    deleted = db.batch_delete_seen_asins(asins=req.asins, seller_id=req.seller_id)
    return {"ok": True, "deleted": deleted}


def run_server(host: str = "127.0.0.1", port: int = 8765) -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        _disable_windows_console_quick_edit()
    config = uvicorn.Config(
        app=app,
        host=host,
        port=port,
        loop="asyncio",
        log_level="warning",
        access_log=False,
        timeout_keep_alive=5,
    )
    server = uvicorn.Server(config)
    asyncio.run(server.serve())


if __name__ == "__main__":
    run_server()
