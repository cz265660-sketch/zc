"""AMZ Watch 选品监控系统（Step 1）Playwright 单窗口两层防风控采集与调度引擎。

第一层：每日自动/手动巡检店铺 Newest Arrivals 前 20 个自然商品，基准对比筛出「今日新品」。
第二层：仅对「今日新品」复用同一浏览器单窗口打开 /dp/{ASIN}，解析大类排名、小类排名与上架时间。
合规准则：若触发亚马逊验证码挑战，立即暂停任务并记录异常提醒人工在可见窗口查看，绝不自动破解或绕过验证码。
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from playwright.async_api import BrowserContext, Page, Playwright, async_playwright

from fbm_automation.config import DATA_DIR
from fbm_automation.step1_selection.db import WatchDatabase, now_local_str

logger = logging.getLogger("amz_watch.collector")

BROWSER_PROFILE_DIR = DATA_DIR / "browser_profile"

BSR_ITEM_RE = re.compile(r"(#\s?[\d,]+\s+in\s+[^\n\r(#]{2,75})")
DATE_FIRST_AVAIL_RE = re.compile(
    r"Date\s+First\s+Available\s*[:\u200f\u200e\s]*([A-Za-z]+\s+\d{1,2},\s+\d{4}|\d{4}[-/]\d{1,2}[-/]\d{1,2})",
    re.IGNORECASE,
)


class CaptchaChallengeError(RuntimeError):
    """触发亚马逊验证码挑战（严禁自动绕过，交由人工处理并暂停自动任务）。"""


class InvalidStoreError(RuntimeError):
    """店铺 Seller ID 失效、404 或不存在。"""


class TemporaryPageError(RuntimeError):
    """503 限流或网络超时等临时性页面错误。"""


class PersistentChromeSession:
    """管理本地受控持久化单窗口 Chrome 会话。"""

    def __init__(self, profile_dir: Path | None = None) -> None:
        self.profile_dir = profile_dir or BROWSER_PROFILE_DIR
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw: Playwright | None = None
        self._context: BrowserContext | None = None
        self._zip_verified_for: str = ""

    async def get_page(self) -> Page:
        """获取唯一的活动标签页（若窗口未启动或被用户关闭则重新拉起）。"""
        if self._context is not None:
            try:
                pages = self._context.pages
                if pages:
                    return pages[0]
                return await self._context.new_page()
            except Exception:
                await self.close()

        self._pw = await async_playwright().start()
        launch_kwargs: dict[str, Any] = {
            "user_data_dir": str(self.profile_dir),
            "headless": False,
            "viewport": {"width": 1366, "height": 860},
            "locale": "en-US",
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--no-default-browser-check",
                "--no-first-run",
            ],
        }
        try:
            self._context = await self._pw.chromium.launch_persistent_context(
                channel="chrome",
                **launch_kwargs,
            )
        except Exception as exc:
            logger.warning("启动本机 Chrome 失败 (%s)，回退使用内置 Chromium", exc)
            self._context = await self._pw.chromium.launch_persistent_context(**launch_kwargs)

        # 关闭多余空白页，严格维持单窗口单标签页
        pages = self._context.pages
        page = pages[0] if pages else await self._context.new_page()
        for extra in pages[1:]:
            try:
                await extra.close()
            except Exception:
                pass
        return page

    async def close(self) -> None:
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
            self._context = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None
        self._zip_verified_for = ""

    async def open_url_in_window(self, url: str) -> None:
        """在受控单窗口中打开指定店铺或商品链接供人工查看。"""
        page = await self.get_page()
        await page.bring_to_front()
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)

    async def _check_page_health(self, page: Page, status_code: int | None = None) -> None:
        """检测页面是否触发验证码挑战、503 限流或 404 狗页。"""
        url_lower = page.url.lower()
        title_text = (await page.title()).lower()
        body_snippet = await page.evaluate(
            "() => (document.body ? document.body.innerText.slice(0, 2500) : '')"
        )
        body_lower = body_snippet.lower()

        if (
            "validatecaptcha" in url_lower
            or "enter the characters you see below" in body_lower
            or "type the characters you see in this image" in body_lower
        ):
            raise CaptchaChallengeError(
                "触发亚马逊验证码页面，已自动暂停任务（请在弹出的 Chrome 窗口手动确认或稍后重试）"
            )

        if status_code == 404 or "sorry! we couldn't find that page" in body_lower:
            raise InvalidStoreError("亚马逊返回 404 页面（卖家记号可能不完整或店铺已失效）")

        if status_code == 503 or "sorry! something went wrong on our end" in body_lower:
            raise TemporaryPageError("亚马逊返回 503 繁忙狗页，需冷却休息后重试")

        if "page not found" in title_text:
            raise InvalidStoreError("页面不存在 (Page Not Found)")

    async def ensure_us_zip_code(self, zip_code: str = "10001") -> None:
        """确保亚马逊左上角配送地址已锁定为美国邮编（如 10001），避免 FBM 商品被隐藏。"""
        zip_code = (zip_code or "10001").strip()
        if self._zip_verified_for == zip_code:
            return

        page = await self.get_page()
        resp = await page.goto(
            "https://www.amazon.com/?language=en_US",
            wait_until="domcontentloaded",
            timeout=45000,
        )
        await asyncio.sleep(2.0)
        await self._check_page_health(page, resp.status if resp else None)

        loc_text = await page.evaluate(
            """() => {
                const el = document.querySelector('#glow-ingress-line2');
                return el ? el.innerText.trim() : '';
            }"""
        )
        if zip_code in loc_text or "new york" in loc_text.lower():
            self._zip_verified_for = zip_code
            return

        try:
            trigger = page.locator("#nav-global-location-popover-link")
            if await trigger.count() > 0:
                await trigger.first.click(timeout=5000)
                zip_input = page.locator("#GLUXZipUpdateInput")
                await zip_input.wait_for(state="visible", timeout=7000)
                await zip_input.fill(zip_code)
                await asyncio.sleep(0.5)
                apply_btn = page.locator("#GLUXZipUpdate input, #GLUXZipUpdate")
                await apply_btn.first.click(timeout=5000)
                await asyncio.sleep(1.5)
                done_btn = page.locator(
                    "button[name='glowDoneButton'], #GLUXConfirmClose"
                )
                if await done_btn.count() > 0:
                    try:
                        await done_btn.first.click(timeout=3000)
                    except Exception:
                        pass
                await page.reload(wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(1.5)
                self._zip_verified_for = zip_code
        except Exception as exc:
            logger.warning("自动设置美国邮编 %s 未完全生效（可手动在窗口左上角确认）: %s", zip_code, exc)

    async def fetch_store_newest_arrivals(
        self, seller_id: str, top_n: int = 20, us_zip: str = "10001"
    ) -> dict[str, Any]:
        """第一层：访问店铺 Newest Arrivals 第一页并提取前 top_n 个非广告商品。"""
        if len(seller_id) < 9 or not seller_id.startswith("A"):
            raise InvalidStoreError(f"Seller ID ({seller_id}) 长度或格式无效")

        await self.ensure_us_zip_code(us_zip)
        page = await self.get_page()

        url = f"https://www.amazon.com/s?me={seller_id}&s=date-desc-rank&language=en_US"
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(random.uniform(2.2, 3.8))
        await self._check_page_health(page, resp.status if resp else None)

        extracted = await page.evaluate(
            """(maxItems) => {
                const bodyText = document.body ? document.body.innerText : '';
                const noResult = (
                    bodyText.includes('No results for') ||
                    bodyText.includes('did not match any products')
                );

                // 尝试提取店铺显示名称
                let storeName = '';
                const storeHeader = document.querySelector(
                    '#s-skipLinkTargetForMainSearchResults ~ div h1 span, .s-desktop-toolbar .a-color-state'
                );
                if (storeHeader && storeHeader.innerText) {
                    storeName = storeHeader.innerText.replace(/^["“]|["”]$/g, '').trim();
                }

                const cards = Array.from(
                    document.querySelectorAll('div[data-component-type="s-search-result"][data-asin]')
                );
                const items = [];
                const seen = new Set();

                for (const card of cards) {
                    const asin = (card.getAttribute('data-asin') || '').trim();
                    if (!asin || seen.has(asin)) continue;

                    // 排除 Sponsored 广告卡片
                    if (card.classList.contains('AdHolder')) continue;
                    const cardText = card.innerText || '';
                    const spLabel = card.querySelector('.puis-sponsored-label-text, [data-component-type="sp-sponsored-result"]');
                    if (spLabel) continue;

                    const titleEl = card.querySelector('h2 span') || card.querySelector('h2');
                    const imgEl = card.querySelector('img.s-image');
                    const priceEl = card.querySelector('.a-price .a-offscreen');

                    items.push({
                        asin: asin,
                        title: titleEl ? titleEl.innerText.trim() : '',
                        image_url: imgEl ? (imgEl.getAttribute('src') || '') : '',
                        price: priceEl ? priceEl.innerText.trim() : ''
                    });
                    seen.add(asin);
                    if (items.length >= maxItems) break;
                }

                return {
                    no_result: noResult && items.length === 0,
                    store_name: storeName,
                    items: items
                };
            }""",
            top_n,
        )

        if extracted.get("no_result") and not extracted.get("items"):
            raise InvalidStoreError("该卖家店铺前台无在售商品或店铺已关闭")

        return {
            "store_name": extracted.get("store_name") or "",
            "items": extracted.get("items") or [],
        }

    async def fetch_asin_native_details(self, asin: str, us_zip: str = "10001") -> dict[str, str]:
        """第二层：访问 /dp/{ASIN} 原生详情页，解析大类排名、小类排名与上架时间。"""
        await self.ensure_us_zip_code(us_zip)
        page = await self.get_page()

        url = f"https://www.amazon.com/dp/{asin}?th=1&psc=1&language=en_US"
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(random.uniform(2.0, 3.5))
        await self._check_page_health(page, resp.status if resp else None)

        raw_info = await page.evaluate(
            """() => {
                // 使用 textContent 读取折叠手风琴面板（如 Additional details / Item details）内的隐藏行
                const rowNodes = document.querySelectorAll(
                    '#prodDetails tr, #detailBullets_feature_div li, #detailBulletsWrapper_feature_div li, ' +
                    '#productDetails_detailBullets_sections1 tr, #productDetails_db_sections tr, #SalesRank'
                );
                const lines = [];
                rowNodes.forEach(node => {
                    if (node && node.textContent) {
                        lines.push(node.textContent.replace(/\\s+/g, ' ').trim());
                    }
                });

                let combined = lines.join('\\n');
                if (!combined) {
                    const fallback = document.querySelector('#prodDetails, #detailBulletsWrapper_feature_div');
                    combined = fallback ? fallback.textContent.replace(/\\s+/g, ' ') : '';
                }

                const priceEl = document.querySelector(
                    '#corePrice_feature_div .a-price .a-offscreen, #corePriceDisplay_desktop_feature_div .a-price .a-offscreen, .a-price .a-offscreen'
                );
                const imgEl = document.querySelector('#landingImage, #imgBlkFront');
                const titleEl = document.querySelector('#productTitle, #title');

                return {
                    detail_text: combined,
                    title: titleEl ? titleEl.textContent.trim() : '',
                    price: priceEl ? priceEl.textContent.trim() : '',
                    image_url: imgEl ? (imgEl.getAttribute('src') || '') : ''
                };
            }"""
        )

        detail_text: str = raw_info.get("detail_text") or ""
        ranks = [m.strip() for m in BSR_ITEM_RE.findall(detail_text)]
        # 去重保持顺序
        unique_ranks: list[str] = []
        for r in ranks:
            cleaned = re.sub(r"\s+", " ", r).strip()
            if cleaned not in unique_ranks:
                unique_ranks.append(cleaned)

        bsr_major = unique_ranks[0] if len(unique_ranks) >= 1 else ""
        bsr_minor = unique_ranks[1] if len(unique_ranks) >= 2 else ""

        date_match = DATE_FIRST_AVAIL_RE.search(detail_text)
        date_first_avail = date_match.group(1).strip() if date_match else ""

        return {
            "bsr_major_rank": bsr_major,
            "bsr_minor_rank": bsr_minor,
            "date_first_available": date_first_avail,
            "title": raw_info.get("title") or "",
            "price": raw_info.get("price") or "",
            "image_url": raw_info.get("image_url") or "",
        }

    async def search_top_asins_by_title(
        self,
        product_title: str,
        top_k: int = 5,
        exclude_asin: str = "",
        us_zip: str = "10001",
    ) -> list[str]:
        """裂变步骤 B：用商品标题在亚马逊美国站前台搜索，提取自然排名前 top_k 个竞品 ASIN。"""
        cleaned = re.sub(r"[\[\]【】()（）|｜/]+", " ", product_title or "")
        words = [w for w in cleaned.split() if len(w) > 1]
        query = " ".join(words[:14])[:120].strip()
        if not query:
            return []

        await self.ensure_us_zip_code(us_zip)
        page = await self.get_page()

        url = f"https://www.amazon.com/s?k={quote_plus(query)}&language=en_US"
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(random.uniform(2.2, 3.6))
        await self._check_page_health(page, resp.status if resp else None)

        asins: list[str] = await page.evaluate(
            """({ maxCount, skipAsin }) => {
                const cards = Array.from(
                    document.querySelectorAll('div[data-component-type="s-search-result"][data-asin]')
                );
                const out = [];
                const seen = new Set();
                for (const card of cards) {
                    const asin = (card.getAttribute('data-asin') || '').trim();
                    if (!asin || asin === skipAsin || seen.has(asin)) continue;
                    if (card.classList.contains('AdHolder')) continue;
                    const sp = card.querySelector('.puis-sponsored-label-text, [data-component-type="sp-sponsored-result"]');
                    if (sp) continue;
                    out.push(asin);
                    seen.add(asin);
                    if (out.length >= maxCount) break;
                }
                return out;
            }""",
            {"maxCount": top_k, "skipAsin": exclude_asin},
        )
        return asins or []

    async def fetch_asin_seller_info(self, asin: str, us_zip: str = "10001") -> dict[str, str]:
        """裂变步骤 C：访问竞品 /dp/{ASIN} 页面，提取其购物车第三方卖家 Seller ID 与店铺名。"""
        await self.ensure_us_zip_code(us_zip)
        page = await self.get_page()

        url = f"https://www.amazon.com/dp/{asin}?th=1&psc=1&language=en_US"
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(random.uniform(2.0, 3.4))
        await self._check_page_health(page, resp.status if resp else None)

        seller_info = await page.evaluate(
            """() => {
                const candidates = [
                    document.querySelector('#sellerProfileTriggerId'),
                    ...Array.from(document.querySelectorAll('#merchant-info a, #tabular-buybox a, #shipsFromSoldBy_feature_div a, #buybox a'))
                ].filter(Boolean);

                for (const a of candidates) {
                    const href = a.getAttribute('href') || '';
                    const m = href.match(/[?&](?:seller|me)=(A[A-Z0-9]{9,20})/i);
                    if (m && m[1]) {
                        return {
                            seller_id: m[1].toUpperCase(),
                            merchant_name: (a.innerText || '').trim()
                        };
                    }
                }
                return { seller_id: '', merchant_name: '' };
            }"""
        )
        return {
            "seller_id": seller_info.get("seller_id") or "",
            "merchant_name": seller_info.get("merchant_name") or "",
        }


class ScanEngine:
    """单窗口任务协调器：统一调度第一层扫店、第二层补详情与每日 09:00–15:00 自动定时窗口。"""

    def __init__(self, db: WatchDatabase) -> None:
        self.db = db
        self.browser = PersistentChromeSession()
        self._lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._current_task: asyncio.Task[Any] | None = None
        self._scheduler_task: asyncio.Task[Any] | None = None

        self.state: dict[str, Any] = {
            "running": False,
            "phase": "idle",  # idle | scanning_stores | resting | enriching_details | stopping
            "task_type": "",
            "current_store_seq": 0,
            "current_seller_id": "",
            "done_stores": 0,
            "total_stores": 0,
            "new_arrivals_found": 0,
            "done_details": 0,
            "total_details": 0,
            "wait_remaining_sec": 0,
            "message": "空闲待命",
            "last_finished_at": "",
        }

    def get_status(self) -> dict[str, Any]:
        settings = self.db.get_settings()
        in_window = self._is_in_auto_window(
            settings.get("window_start", "09:00"),
            settings.get("window_end", "15:00"),
        )
        return {
            **self.state,
            "auto_enabled": settings.get("auto_enabled", "1") == "1",
            "window_start": settings.get("window_start", "09:00"),
            "window_end": settings.get("window_end", "15:00"),
            "in_auto_window": in_window,
        }

    @staticmethod
    def _is_in_auto_window(start_hm: str, end_hm: str) -> bool:
        try:
            now_hm = datetime.now().strftime("%H:%M")
            return start_hm <= now_hm <= end_hm
        except Exception:
            return False

    async def _interruptible_sleep(self, seconds: float, status_prefix: str = "等待间隔") -> bool:
        """支持秒级倒计时更新与随时中断的睡眠。若收到停止信号则返回 False。"""
        remaining = int(round(seconds))
        while remaining > 0:
            if self._stop_event.is_set():
                self.state["wait_remaining_sec"] = 0
                return False
            self.state["wait_remaining_sec"] = remaining
            self.state["message"] = f"{status_prefix}（剩余 {remaining} 秒）"
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=1.0)
                self.state["wait_remaining_sec"] = 0
                return False
            except asyncio.TimeoutError:
                remaining -= 1
        self.state["wait_remaining_sec"] = 0
        return not self._stop_event.is_set()

    def request_stop(self) -> bool:
        if not self.state["running"]:
            return False
        self._stop_event.set()
        self.state["phase"] = "stopping"
        self.state["message"] = "已收到停止指令，当前页面完成后立即停止..."
        return True

    def trigger_store_scan(
        self,
        stores: list[dict[str, Any]],
        task_type: str = "manual",
        run_tier2_after: bool = True,
    ) -> bool:
        if self._lock.locked() or self.state["running"]:
            return False
        self._current_task = asyncio.create_task(
            self._run_pipeline(stores=stores, task_type=task_type, run_tier2_after=run_tier2_after)
        )
        return True

    async def force_start_store_scan(
        self,
        stores: list[dict[str, Any]],
        task_type: str = "manual",
        run_tier2_after: bool = True,
    ) -> bool:
        """结束当前运行中的旧任务（如有），并立即启动指定范围的扫描任务。"""
        if self.state["running"] or self._lock.locked():
            self.request_stop()
            if self._current_task and not self._current_task.done():
                try:
                    await asyncio.wait_for(self._current_task, timeout=12.0)
                except Exception:
                    pass
        return self.trigger_store_scan(
            stores=stores,
            task_type=task_type,
            run_tier2_after=run_tier2_after,
        )

    def trigger_fission(
        self,
        seed_stores: list[dict[str, Any]],
        products_per_seed: int = 3,
        asins_per_product: int = 5,
    ) -> bool:
        """触发手动裂变任务（3×3×5：取种子店最新 3 款产品 -> 搜前 5 竞品 ASIN -> 提取去重卖家记号）。"""
        if self._lock.locked() or self.state["running"]:
            return False
        self._current_task = asyncio.create_task(
            self._run_fission_pipeline(
                seed_stores=seed_stores,
                products_per_seed=products_per_seed,
                asins_per_product=asins_per_product,
            )
        )
        return True

    def trigger_detail_enrichment_only(self) -> bool:
        if self._lock.locked() or self.state["running"]:
            return False
        self._current_task = asyncio.create_task(
            self._run_pipeline(stores=[], task_type="manual", run_tier2_after=True)
        )
        return True

    async def open_store_manually(self, store_id: int) -> dict[str, Any]:
        store = self.db.get_store_by_id(store_id)
        if not store:
            raise ValueError("未找到对应店铺")
        url = f"https://www.amazon.com/s?me={store['seller_id']}&s=date-desc-rank&language=en_US"
        if not self._lock.locked():
            await self.browser.open_url_in_window(url)
        opened_at = self.db.mark_manual_open(store_id)
        return {"url": url, "last_manual_open_at": opened_at, "opened_in_controlled_chrome": not self._lock.locked()}

    async def _run_pipeline(
        self,
        stores: list[dict[str, Any]],
        task_type: str = "manual",
        run_tier2_after: bool = True,
    ) -> None:
        async with self._lock:
            self._stop_event.clear()
            settings = self.db.get_settings()
            top_n = max(1, min(48, int(settings.get("top_n_per_store", "20") or 20)))
            min_sec = max(5, int(settings.get("interval_min_sec", "15") or 15))
            max_sec = max(min_sec, int(settings.get("interval_max_sec", "35") or 35))
            rest_every = max(1, int(settings.get("rest_every_n_stores", "10") or 10))
            rest_sec = max(10, int(settings.get("rest_duration_sec", "120") or 120))
            us_zip = settings.get("us_zip_code", "10001") or "10001"
            detail_limit = max(1, int(settings.get("detail_daily_limit", "150") or 150))

            self.state.update(
                {
                    "running": True,
                    "phase": "scanning_stores" if stores else "enriching_details",
                    "task_type": task_type,
                    "current_store_seq": 0,
                    "current_seller_id": "",
                    "done_stores": 0,
                    "total_stores": len(stores),
                    "new_arrivals_found": 0,
                    "done_details": 0,
                    "total_details": 0,
                    "wait_remaining_sec": 0,
                    "message": "正在启动本地受控 Chrome 窗口...",
                }
            )

            captcha_halted = False

            try:
                # ---------------- 第一层：逐店扫描 Newest Arrivals ----------------
                for idx, store in enumerate(stores, start=1):
                    if self._stop_event.is_set():
                        break

                    # 自动模式下若已超出每日结束时间窗则优雅收尾（支持次日或手动续扫）
                    if task_type == "auto":
                        cur_settings = self.db.get_settings()
                        if cur_settings.get("auto_enabled", "1") != "1" or not self._is_in_auto_window(
                            cur_settings.get("window_start", "09:00"),
                            cur_settings.get("window_end", "15:00"),
                        ):
                            self.state["message"] = "已离开自动采集时段，自动暂停归档"
                            break

                    seq = store["id"]
                    sid = store["seller_id"]
                    self.state["phase"] = "scanning_stores"
                    self.state["current_store_seq"] = seq
                    self.state["current_seller_id"] = sid
                    self.state["message"] = f"正在采集店铺 #{seq:03d} ({sid}) [{idx}/{len(stores)}]..."

                    try:
                        fetched = await self.browser.fetch_store_newest_arrivals(
                            seller_id=sid, top_n=top_n, us_zip=us_zip
                        )
                        outcome = self.db.record_store_scan_success(
                            store_id=seq,
                            seller_id=sid,
                            products=fetched["items"],
                            task_type=task_type,
                            detected_store_name=fetched["store_name"],
                        )
                        self.state["new_arrivals_found"] += outcome.get("new_count", 0)
                    except CaptchaChallengeError as exc:
                        self.db.record_store_scan_failure(
                            store_id=seq,
                            seller_id=sid,
                            anomaly_type="captcha",
                            error_detail=str(exc),
                            task_type=task_type,
                            disable_store=False,
                        )
                        self.state["message"] = str(exc)
                        captcha_halted = True
                        break
                    except InvalidStoreError as exc:
                        self.db.record_store_scan_failure(
                            store_id=seq,
                            seller_id=sid,
                            anomaly_type="invalid_store",
                            error_detail=str(exc),
                            task_type=task_type,
                            disable_store=True,
                        )
                    except Exception as exc:
                        logger.exception("扫描店铺 %s 异常", sid)
                        self.db.record_store_scan_failure(
                            store_id=seq,
                            seller_id=sid,
                            anomaly_type="network_or_503",
                            error_detail=f"抓取失败: {exc}",
                            task_type=task_type,
                            disable_store=False,
                        )

                    self.state["done_stores"] = idx

                    # 若还有下一家店铺，执行防风控节流间隔（实时读取最新 settings 配置）
                    if idx < len(stores) and not self._stop_event.is_set():
                        live_cfg = self.db.get_settings()
                        min_sec = max(5, int(live_cfg.get("interval_min_sec", "15") or 15))
                        max_sec = max(min_sec, int(live_cfg.get("interval_max_sec", "35") or 35))
                        rest_every = max(1, int(live_cfg.get("rest_every_n_stores", "10") or 10))
                        rest_sec = max(10, int(live_cfg.get("rest_duration_sec", "120") or 120))
                        if idx % rest_every == 0:
                            self.state["phase"] = "resting"
                            keep_going = await self._interruptible_sleep(
                                rest_sec,
                                f"已连续巡检 {idx} 家店铺，防风控阶段休息中",
                            )
                        else:
                            delay = random.uniform(min_sec, max_sec)
                            keep_going = await self._interruptible_sleep(
                                delay,
                                f"已完成 #{seq:03d}，单店防风控随机间隔",
                            )
                        if not keep_going:
                            break

                # ---------------- 第二层：对「今日新品」补抓 /dp/{ASIN} 详情页 ----------------
                if run_tier2_after and not captcha_halted and not self._stop_event.is_set():
                    live_cfg = self.db.get_settings()
                    detail_limit = max(1, int(live_cfg.get("detail_daily_limit", "150") or 150))
                    pending = self.db.get_pending_detail_arrivals(limit=detail_limit)
                    self.state["total_details"] = len(pending)
                    self.state["done_details"] = 0

                    for d_idx, item in enumerate(pending, start=1):
                        if self._stop_event.is_set():
                            break
                        asin = item["asin"]
                        self.state["phase"] = "enriching_details"
                        self.state["current_seller_id"] = asin
                        self.state["message"] = (
                            f"第二层详情补全：正在解析 /dp/{asin} 排名与上架日期 [{d_idx}/{len(pending)}]..."
                        )

                        try:
                            detail = await self.browser.fetch_asin_native_details(asin=asin, us_zip=us_zip)
                            self.db.update_arrival_detail(
                                asin=asin,
                                bsr_major_rank=detail["bsr_major_rank"],
                                bsr_minor_rank=detail["bsr_minor_rank"],
                                date_first_available=detail["date_first_available"],
                                price=detail["price"],
                                image_url=detail["image_url"],
                                title=detail.get("title", ""),
                                success=True,
                            )
                        except CaptchaChallengeError as exc:
                            self.db.record_store_scan_failure(
                                store_id=item.get("store_seq") or 0,
                                seller_id=item.get("seller_id") or asin,
                                anomaly_type="captcha",
                                error_detail=f"详情页 /dp/{asin} 触发验证码: {exc}",
                                task_type=task_type,
                                disable_store=False,
                            )
                            self.state["message"] = str(exc)
                            captcha_halted = True
                            break
                        except Exception as exc:
                            logger.warning("补抓详情 /dp/%s 失败: %s", asin, exc)
                            self.db.update_arrival_detail(asin=asin, success=False)

                        self.state["done_details"] = d_idx
                        if d_idx < len(pending) and not self._stop_event.is_set():
                            cur_cfg = self.db.get_settings()
                            d_min = max(2, int(cur_cfg.get("detail_interval_min_sec", "8") or 8))
                            d_max = max(d_min, int(cur_cfg.get("detail_interval_max_sec", "17") or 17))
                            keep_going = await self._interruptible_sleep(
                                random.uniform(d_min, d_max),
                                f"已完成 /dp/{asin}，详情页防风控间隔",
                            )
                            if not keep_going:
                                break

            finally:
                finished_time = now_local_str()
                if captcha_halted:
                    final_msg = "因触发亚马逊验证码已安全暂停，请在 Chrome 窗口确认后重新触发"
                elif self._stop_event.is_set():
                    final_msg = f"任务已手动停止（{finished_time[11:16]}）"
                else:
                    final_msg = (
                        f"最近一轮完成（扫店 {self.state['done_stores']}/{self.state['total_stores']}，"
                        f"新增 {self.state['new_arrivals_found']} 件）"
                    )
                self.state.update(
                    {
                        "running": False,
                        "phase": "idle",
                        "wait_remaining_sec": 0,
                        "message": final_msg,
                        "last_finished_at": finished_time,
                    }
                )

    async def _run_fission_pipeline(
        self,
        seed_stores: list[dict[str, Any]],
        products_per_seed: int = 3,
        asins_per_product: int = 5,
    ) -> None:
        """执行店铺裂变：种子店最新 3 款产品 -> 标题搜前 5 竞品 ASIN -> 解析去重卖家记号入库。"""
        async with self._lock:
            self._stop_event.clear()
            settings = self.db.get_settings()
            us_zip = settings.get("us_zip_code", "10001") or "10001"

            discovered_count = 0
            inspected_asins: set[str] = set()
            captcha_halted = False

            self.state.update(
                {
                    "running": True,
                    "phase": "fission",
                    "task_type": "fission",
                    "current_store_seq": 0,
                    "current_seller_id": "",
                    "done_stores": 0,
                    "total_stores": len(seed_stores),
                    "new_arrivals_found": 0,
                    "done_details": 0,
                    "total_details": 0,
                    "wait_remaining_sec": 0,
                    "message": f"启动种子裂变：共 {len(seed_stores)} 家种子店...",
                }
            )

            try:
                for s_idx, seed in enumerate(seed_stores, start=1):
                    if self._stop_event.is_set() or captcha_halted:
                        break

                    seed_sid = seed["seller_id"]
                    seed_seq = seed["id"]
                    self.state["current_store_seq"] = seed_seq
                    self.state["current_seller_id"] = seed_sid
                    self.state["message"] = (
                        f"[裂变 {s_idx}/{len(seed_stores)}] 正在提取种子店 {seed_sid} 最新 {products_per_seed} 款产品..."
                    )

                    try:
                        store_res = await self.browser.fetch_store_newest_arrivals(
                            seller_id=seed_sid,
                            top_n=max(products_per_seed, 3),
                            us_zip=us_zip,
                        )
                        seed_products = [
                            p for p in (store_res.get("items") or []) if p.get("title")
                        ][:products_per_seed]
                    except CaptchaChallengeError as exc:
                        self.state["message"] = str(exc)
                        captcha_halted = True
                        break
                    except Exception as exc:
                        logger.warning("裂变读取种子店 %s 失败: %s", seed_sid, exc)
                        self.state["done_stores"] = s_idx
                        continue

                    if not await self._interruptible_sleep(
                        random.uniform(6, 11),
                        f"[裂变 {s_idx}/{len(seed_stores)}] 已取 {len(seed_products)} 款产品，准备前台搜索",
                    ):
                        break

                    for p_idx, prod in enumerate(seed_products, start=1):
                        if self._stop_event.is_set() or captcha_halted:
                            break

                        p_title = prod.get("title", "")
                        p_asin = prod.get("asin", "")
                        self.state["message"] = (
                            f"[裂变 种子{s_idx}/{len(seed_stores)} · 产品{p_idx}/{len(seed_products)}] "
                            f"搜索标题前 {asins_per_product} 个竞品 ASIN（已新增卖家 {discovered_count} 家）..."
                        )

                        try:
                            comp_asins = await self.browser.search_top_asins_by_title(
                                product_title=p_title,
                                top_k=asins_per_product,
                                exclude_asin=p_asin,
                                us_zip=us_zip,
                            )
                        except CaptchaChallengeError as exc:
                            self.state["message"] = str(exc)
                            captcha_halted = True
                            break
                        except Exception as exc:
                            logger.warning("裂变标题搜索失败 (%s): %s", p_asin, exc)
                            continue

                        if not await self._interruptible_sleep(
                            random.uniform(7, 13),
                            f"搜索到 {len(comp_asins)} 个竞品 ASIN，准备提取卖家记号",
                        ):
                            break

                        for a_idx, c_asin in enumerate(comp_asins, start=1):
                            if self._stop_event.is_set() or captcha_halted:
                                break
                            if c_asin in inspected_asins:
                                continue
                            inspected_asins.add(c_asin)

                            self.state["message"] = (
                                f"[裂变 种子{s_idx}/{len(seed_stores)} · 产品{p_idx}/{len(seed_products)} · "
                                f"竞品{a_idx}/{len(comp_asins)}] 解析 /dp/{c_asin} 卖家（已新增 {discovered_count} 家）..."
                            )

                            try:
                                seller_info = await self.browser.fetch_asin_seller_info(
                                    asin=c_asin,
                                    us_zip=us_zip,
                                )
                                found_sid = seller_info.get("seller_id") or ""
                                if found_sid and found_sid != seed_sid:
                                    rec = self.db.record_fission_discovery(
                                        discovered_seller_id=found_sid,
                                        merchant_name=seller_info.get("merchant_name") or "",
                                        via_asin=c_asin,
                                        via_product_title=p_title,
                                        seed_seller_id=seed_sid,
                                    )
                                    if rec.get("added"):
                                        discovered_count += 1
                                        self.state["new_arrivals_found"] = discovered_count
                            except CaptchaChallengeError as exc:
                                self.state["message"] = str(exc)
                                captcha_halted = True
                                break
                            except Exception as exc:
                                logger.warning("解析竞品卖家 /dp/%s 失败: %s", c_asin, exc)

                            if not await self._interruptible_sleep(
                                random.uniform(8, 15),
                                f"已检查 /dp/{c_asin}（累计新增卖家 {discovered_count} 家），防风控间隔",
                            ):
                                break

                    self.state["done_stores"] = s_idx

            finally:
                finished_time = now_local_str()
                if captcha_halted:
                    msg = f"裂变遇到验证码已安全暂停（本次已入库 {discovered_count} 家新卖家）"
                elif self._stop_event.is_set():
                    msg = f"裂变已手动停止（本次已入库 {discovered_count} 家新卖家）"
                else:
                    msg = f"裂变完成！共去重入库 {discovered_count} 家新监控店铺"

                self.state.update(
                    {
                        "running": False,
                        "phase": "idle",
                        "wait_remaining_sec": 0,
                        "message": msg,
                        "last_finished_at": finished_time,
                    }
                )

    # -------------------- 每日 09:00–15:00 后台定时调度循环 --------------------

    def start_auto_scheduler(self) -> None:
        if self._scheduler_task is None or self._scheduler_task.done():
            self._scheduler_task = asyncio.create_task(self._auto_scheduler_loop())

    async def shutdown(self) -> None:
        self._stop_event.set()
        if self._scheduler_task and not self._scheduler_task.done():
            self._scheduler_task.cancel()
        if self._current_task and not self._current_task.done():
            try:
                await asyncio.wait_for(self._current_task, timeout=5.0)
            except Exception:
                pass
        await self.browser.close()

    async def _auto_scheduler_loop(self) -> None:
        """每 45 秒检查一次是否处于每日自动采集时段且存在今日未扫店铺。"""
        # 启动后留出 20 秒缓冲时间，方便用户先查看看板或调整配置
        await asyncio.sleep(20.0)
        last_captcha_pause_date = ""

        while True:
            try:
                settings = self.db.get_settings()
                auto_on = settings.get("auto_enabled", "1") == "1"
                in_win = self._is_in_auto_window(
                    settings.get("window_start", "09:00"),
                    settings.get("window_end", "15:00"),
                )
                today = datetime.now().strftime("%Y-%m-%d")

                if auto_on and in_win and not self.state["running"] and last_captcha_pause_date != today:
                    unscanned = self.db.get_stores_for_scan(skip_scanned_today=True)
                    pending_details = self.db.get_pending_detail_arrivals(limit=10)
                    if unscanned or pending_details:
                        logger.info("自动采集窗口触发：今日待扫店铺 %d 家", len(unscanned))
                        await self._run_pipeline(
                            stores=unscanned,
                            task_type="auto",
                            run_tier2_after=True,
                        )
                        if "验证码" in (self.state.get("message") or ""):
                            last_captcha_pause_date = today
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("自动调度循环异常: %s", exc)

            await asyncio.sleep(45.0)
