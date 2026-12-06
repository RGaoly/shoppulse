"""ShopPulse 浏览器 adapter：用 Playwright 驱动真实前端页面完成商户走查（op=ui），
其余 op 复用 REST adapter。只通过页面可见元素读写，不调用项目代码，也不读取评测用例/答案。

依赖：pip install playwright && python -m playwright install chromium
环境变量：SHOPPULSE_BASE_URL（默认 http://127.0.0.1:8000）、EVAL_CDP_URL（可选：连接已运行的 Chrome）、
EVAL_CHROMIUM_EXECUTABLE（可选：指定 Chromium 程序）、EVAL_UI_SHOTS（可选：截图输出目录）。
"""
from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .base import NotSupported, empty_obs
from .shoppulse_http import ShopPulseHttpAdapter

FILE_INPUTS = {"store_profile": "store_profile", "sku_master": "sku_master", "orders": "orders",
               "order_items": "order_items", "ops_traffic_daily": "ops_traffic"}
TIMEOUT_MS = 30000


class ShopPulseBrowserAdapter(ShopPulseHttpAdapter):
    name = "shoppulse_browser"

    def __init__(self, base_url: Optional[str] = None, timeout: float = 60.0):
        super().__init__(base_url, timeout)
        self._pw = self._browser = self._bctx = self._page = None
        self._console: List[str] = []
        self._failed: List[str] = []
        self._dialogs: List[str] = []
        self._shots = os.environ.get("EVAL_UI_SHOTS")
        self._n = 0

    def describe(self) -> Dict[str, Any]:
        d = super().describe()
        d["name"] = self.name
        return d

    def capabilities(self) -> List[str]:
        return super().capabilities() + ["browser"]

    def open_store(self, dataset_id, files, meta):
        s = super().open_store(dataset_id, files, meta)
        s["files"] = files
        return s

    def close_store(self, session):
        super().close_store(session)

    # ---- 浏览器生命周期：每次 open/open_store 使用全新上下文（无 cookie / localStorage）
    def _ensure_browser(self):
        if self._browser:
            return
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as e:  # 未安装即视为能力缺失，而非通过
            raise NotSupported("browser（未安装 playwright）") from e
        self._pw = sync_playwright().start()
        cdp = os.environ.get("EVAL_CDP_URL")
        executable = os.environ.get("EVAL_CHROMIUM_EXECUTABLE")
        self._browser = (self._pw.chromium.connect_over_cdp(cdp) if cdp else
                         self._pw.chromium.launch(headless=True, executable_path=executable or None))

    def _cleanup_page(self):
        if self._page:
            try:  # 清掉走查中创建的导入门店，避免残留
                self._page.evaluate("""async () => { const m = JSON.parse(localStorage.getItem('shoppulse_import') || 'null');
                    if (m) await fetch('/api/merchant/' + encodeURIComponent(m.store_id), {method: 'DELETE'}); }""")
            except Exception:
                pass
            try:
                self._bctx.close()
            except Exception:
                pass
        self._page = self._bctx = None

    def _new_page(self):
        self._ensure_browser()
        self._cleanup_page()
        self._console, self._failed, self._dialogs = [], [], []
        self._bctx = self._browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN")
        self._bctx.set_default_timeout(TIMEOUT_MS)
        pg = self._page = self._bctx.new_page()
        pg.on("console", lambda m: self._console.append(m.text[:300]) if m.type == "error" else None)
        pg.on("pageerror", lambda e: self._console.append(str(e)[:300]))
        pg.on("response", lambda r: self._failed.append(f"{r.status} {r.url}"[:300]) if r.status >= 500 else None)
        pg.on("requestfailed", lambda r: self._failed.append(f"FAILED {r.url}"[:300]))

        def on_dialog(d):
            self._dialogs.append(d.message[:300])
            d.accept()
        pg.on("dialog", on_dialog)
        pg.goto(self.base + "/", wait_until="networkidle")
        pg.wait_for_function("document.getElementById('storeTitle').textContent.trim().length > 0")
        return pg

    def _idle(self):
        """等待页面请求结束（前端 perform() 期间按钮禁用 / notice 展示）。"""
        pg = self._page
        pg.wait_for_timeout(120)
        try:
            pg.wait_for_load_state("networkidle", timeout=TIMEOUT_MS)
        except Exception:
            pass
        pg.wait_for_timeout(150)

    def _txt(self, sel: str) -> Optional[str]:
        el = self._page.query_selector(sel)
        return el.inner_text().strip() if el else None

    def _state(self) -> Dict[str, Any]:
        pg = self._page
        link = pg.query_selector("#merchantLinks")
        return {"mode_badge": self._txt("#modeBadge"), "store_title": self._txt("#storeTitle"),
                "kpi_profit": self._txt("#kpiProfit"), "kpi_profit_sub": self._txt("#kpiProfitSub"),
                "kpi_break_even": self._txt("#kpiBE"), "kpi_avg_profit": self._txt("#kpiAvgP"),
                "kpi_orders": self._txt("#kpiOrdersSub"), "notice": self._txt("#notice"),
                "merchant_link_visible": bool(link and link.is_visible()),
                "console_errors": self._console[:10] or None, "failed_requests": self._failed[:10] or None,
                "dialogs": self._dialogs[-5:]}

    def _tab(self, idx: int):
        self._page.evaluate("i => { const b = [...document.querySelectorAll('button')].find(x => (x.getAttribute('onclick') || '').startsWith('switchTab(' + i)); if (b) b.click(); }", idx)

    def _fill(self, sel: str, value: Any):
        self._page.fill(sel, "" if value is None else str(value))

    @staticmethod
    def _y(fen: Any) -> Optional[str]:
        return None if fen is None else f"{int(fen) / 100:.2f}"

    def _ui_import(self, files: Dict[str, str]) -> Dict[str, Any]:
        pg = self._page
        self._tab(2)
        with tempfile.TemporaryDirectory() as td:
            for k, content in files.items():
                p = Path(td) / f"{k}.csv"
                p.write_text(content, encoding="utf-8")
                pg.set_input_files(f"#importForm input[name={FILE_INPUTS[k]}]", str(p))
            pg.click("#importForm button[type=submit]")
            pg.wait_for_function("(() => { const t = document.getElementById('importOut').textContent; return t && !t.includes('正在'); })()")
            self._idle()
        text = self._txt("#importOut") or ""
        return {"accepted": text.startswith("已导入"), "text": text}

    # ---- op=ui
    def _op_ui(self, s, p):
        action = p.get("action")
        t0 = time.perf_counter()
        data: Dict[str, Any] = {}
        if action in ("open", "open_store"):
            pg = self._new_page()
            body = pg.inner_text("body")
            modal = pg.evaluate("""() => [...document.querySelectorAll('dialog[open],[role=dialog],.modal,input[type=checkbox]')]
                .some(e => e.offsetParent !== null && /同意|授权|隐私/.test((e.closest('label,dialog,div') || e).innerText || ''))""")
            data.update({"text": body, "consent_prompt": bool(modal or any("同意" in d for d in self._dialogs)),
                         "title": pg.title()})
            if action == "open_store":
                if not s or "files" not in s:
                    raise NotSupported("ui.open_store 需要数据集")
                data["import"] = self._ui_import(s["files"])
                data["text"] = pg.inner_text("body")
        elif not self._page:
            raise RuntimeError("ui 动作前必须先 open/open_store")
        elif action == "read_kpi":
            pass
        elif action == "import":
            data.update(self._ui_import(p["files"]))
        elif action == "purge":
            self._tab(2)
            self._page.click("#merchantLinks button.danger")
            self._idle()
            data["text"] = (self._txt("#importOut") or "") + " " + (self._txt("#notice") or "")
        elif action == "l0":
            self._tab(2)
            self._fill("#l0Price", self._y(p.get("avg_price_fen")))
            self._fill("#l0Cogs", self._y(p.get("avg_cogs_fen")))
            self._fill("#l0Fixed", self._y(p.get("monthly_fixed_cost_fen")))
            if p.get("daily_orders_bucket"):
                self._page.select_option("#l0Bucket", p["daily_orders_bucket"])
            self._page.click("button[onclick='runL0()']")
            self._idle()
            data["text"] = self._txt("#l0Out")
        elif action == "bundle_sim":
            self._tab(1)
            self._page.select_option("#bCh", p.get("channel", "meituan"))
            for sel, key in (("#bPrice", "proposed_price_fen"), ("#bDisc", "merchant_discount_fen"), ("#bFul", "merchant_fulfillment_fee_fen"),
                             ("#subsidy", "platform_subsidy_fen"), ("#orderPack", "order_packaging_fen")):
                self._fill(sel, self._y(p.get(key, 0)))
            self._fill("#techRate", round(float(p.get("platform_tech_fee_rate", 0)) * 100, 4))
            want = {i["sku_id"]: i["qty"] for i in p.get("items", [])}
            found = self._page.evaluate("""want => { const seen = []; for (const el of document.querySelectorAll('#skuInputs input')) {
                const q = want[el.dataset.sku] || 0; if (!el.disabled) el.value = String(q); if (q) seen.push({sku: el.dataset.sku, disabled: el.disabled}); } return seen; }""", want)
            data["selected_skus"] = found
            self._page.click("button[onclick='runBundleSim()']")
            self._idle()
            data["text"] = self._txt("#bundleOut")
        elif action == "ads_sim":
            self._tab(1)
            self._fill("#aBudget", self._y(p.get("budget_fen")))
            self._fill("#aProf", self._y(p.get("unit_profit_fen")))
            self._fill("#aRed", p.get("attributed_redemptions"))
            self._fill("#aRatio", p.get("incremental_ratio"))
            self._page.click("button[onclick='runAdsSim()']")
            self._idle()
            data["text"] = self._txt("#adsOut")
        elif action in ("chat", "click_chip"):
            before = len(self._page.query_selector_all("#chatBody .msg.ai"))
            if action == "chat":
                self._fill("#chatInput", p["message"])
                self._page.press("#chatInput", "Enter")
            else:
                chips = self._page.query_selector_all("#chatBody .msg.ai:last-child button.chip")
                if chips:
                    chips[min(int(p.get("index", 0)), len(chips) - 1)].click()
                elif self._page.query_selector("#tryRow") and self._page.query_selector("#tryRow").is_visible():
                    self._page.click("#trySend")
                else:
                    raise RuntimeError("页面上没有可继续的澄清入口")
            try:
                self._page.wait_for_function("n => document.querySelectorAll('#chatBody .msg.ai').length > n", arg=before)
            except Exception:
                if action == "chat":  # 回车未触发时改点发送按钮
                    self._page.evaluate("sendPrompt()")
                    self._page.wait_for_function("n => document.querySelectorAll('#chatBody .msg.ai').length > n", arg=before)
                else:
                    raise
            self._idle()
            last = self._page.query_selector_all("#chatBody .msg.ai")[-1]
            data["reply"] = last.inner_text().strip()
            data["chips"] = [c.inner_text().strip() for c in last.query_selector_all("button.chip")]
            if not data["chips"]:
                follow_row = self._page.query_selector("#tryRow")
                follow = self._txt("#tryText")
                data["chips"] = [follow] if follow_row and follow_row.is_visible() and follow else []
        elif action == "add_action":
            btns = [b for b in self._page.query_selector_all("#chatBody .msg.ai:last-child button.offer-go")
                    if b.inner_text().strip() == "记下来"]
            data["added"] = False
            if btns:
                btns[0].click()
                self._idle()
                data["added"] = "已记下" in btns[0].inner_text()
            self._tab(0)
            data["actions_text"] = self._txt("#actionsList")
        else:
            raise NotSupported(f"ui.{action}")
        data.update(self._state())
        if self._shots:
            self._n += 1
            Path(self._shots).mkdir(parents=True, exist_ok=True)
            self._page.screenshot(path=str(Path(self._shots) / f"{self._n:04d}_{action}.png"))
        obs = empty_obs(ok=True, http_status=200)
        obs["data"] = data
        obs["timing"]["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return obs

    def shutdown(self):
        self._cleanup_page()
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
