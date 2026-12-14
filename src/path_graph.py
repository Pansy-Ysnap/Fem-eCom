"""
云图平台人群包自动化 - 路径图模块与浮窗四层点击引擎（核心难点模块）。

分层点击策略（彻底解决坐标偏移与遮挡问题）：
  第一层：Playwright locator.scroll_into_view_if_needed() + locator.click()（主方案）
  第二层：document.elementFromPoint 遮挡检测（自动区分 loading 遮罩 / 弹窗 / 浮窗容器自身）
  第三层：iframe 场景跨坐标系换算（iframe 内坐标叠加父页面偏移与缩放，通过 CDP 顶层派发）
  第四层：兜底点击（locator.click(force=True) 或 DOM el.click()，并显式记录告警日志）
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional, Union

from playwright.sync_api import Frame, Locator, Page, TimeoutError as PlaywrightTimeoutError

import config

logger = logging.getLogger(__name__)

FrameOrPage = Union[Page, Frame]


def _get_top_page(frame_or_page: FrameOrPage) -> Page:
    """
    获取当前上下文对应的顶层 Page 对象。

    :param frame_or_page: Playwright Page 或 Frame 对象
    :return: 顶层 Page 对象
    """
    if isinstance(frame_or_page, Frame):
        return frame_or_page.page
    return frame_or_page


def _is_child_frame(frame_or_page: FrameOrPage) -> bool:
    """
    判断当前上下文是否位于嵌套的 iframe 中（而非顶层主文档）。

    :param frame_or_page: Playwright Page 或 Frame 对象
    :return: 位于子 iframe 返回 True，否则返回 False
    """
    return isinstance(frame_or_page, Frame) and frame_or_page != frame_or_page.page.main_frame


def _inspect_path_graph_mask_state(frame_or_page: FrameOrPage) -> dict[str, Any]:
    """
    严格检测【搜索路径图】模块专属的唯一加载遮罩是否正在显示。

    仅匹配 `config.LOADING_MASK_SELECTORS` 中定义的【搜索路径图】模块唯一遮罩选择器
    （`.search-loading-mask.search-loading-mask-show` 与 `.search-loading-wrapper-show`），
    严禁使用宽泛模糊属性（如 `[class*='loading']`），避免误判常驻容器 `search-loading-block`。

    :param frame_or_page: Playwright Page 或 Frame 对象
    :return: 包含 masked(bool) 与 reason(str) 的诊断字典
    """
    mask_selectors_js = list(config.LOADING_MASK_SELECTORS)
    try:
        return frame_or_page.evaluate(
            """
            ({ maskSelectors }) => {
                const isVisibleEl = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (
                        style.display === 'none' ||
                        style.visibility === 'hidden' ||
                        parseFloat(style.opacity || '1') === 0
                    ) {
                        return false;
                    }
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };

                for (const sel of maskSelectors) {
                    const els = document.querySelectorAll(sel);
                    for (const el of els) {
                        if (isVisibleEl(el)) {
                            const cls = typeof el.className === 'string'
                                ? el.className
                                : (el.getAttribute && el.getAttribute('class')) || '';
                            return {
                                masked: true,
                                reason: `搜索路径图专属遮罩显示中: ${sel} (class="${cls.slice(0, 80)}")`,
                            };
                        }
                    }
                }
                return { masked: false, reason: "" };
            }
            """,
            {"maskSelectors": mask_selectors_js},
        )
    except Exception as exc:
        logger.debug("[路径图] 遮罩状态检测异常（忽略并继续）: %s", exc)
        return {"masked": False, "reason": ""}


def scroll_path_graph_to_center(frame_or_page: FrameOrPage) -> bool:
    """
    定位【搜索路径图】唯一模块并将其滚动至浏览器视口正中间显示。

    :param frame_or_page: Playwright Page 或 Frame 对象
    :return: 成功定位并居中返回 True，未找到模块返回 False
    """
    module_loc = frame_or_page.locator(config.PATH_GRAPH_MODULE_SELECTOR).first
    try:
        module_loc.wait_for(state="visible", timeout=config.TIMEOUT_PATH_GRAPH_LOAD_MS)
        module_loc.evaluate(
            """
            (el) => {
                const chart = el.querySelector('.lightcharts-container') || el;
                chart.scrollIntoView({ behavior: 'instant', block: 'center', inline: 'center' });
            }
            """
        )
        logger.info("[路径图] 已将【搜索路径图】模块滚动至页面中央显示。")
        return True
    except Exception as exc:
        logger.warning("[路径图] 滚动【搜索路径图】模块到页面中央失败: %s", exc)
        return False


def install_sankey_canvas_hook(frame_or_page: FrameOrPage) -> None:
    """
    在【搜索路径图】Canvas 上静默挂载轻量绘制记录 Hook，记录重绘时的节点文本与柱形矩形 CSS 坐标，
    不绘制任何调试图形，不干扰页面正常渲染。

    :param frame_or_page: Playwright Page 或 Frame 对象
    :return: None
    """
    try:
        frame_or_page.evaluate(
            """
            ({ canvasSelector }) => {
                if (window.__YUNTU_SANKEY_HOOK_INSTALLED__) return;
                window.__YUNTU_SANKEY_HOOK_INSTALLED__ = true;
                window.__YUNTU_SANKEY_TEXTS = [];
                window.__YUNTU_SANKEY_RECTS = [];

                const origClearRect = CanvasRenderingContext2D.prototype.clearRect;
                const origFillText = CanvasRenderingContext2D.prototype.fillText;
                const origRect = CanvasRenderingContext2D.prototype.rect;
                const origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                const origFill = CanvasRenderingContext2D.prototype.fill;

                const isTargetCanvas = (canvas) => {
                    if (!canvas) return false;
                    const target = document.querySelector(canvasSelector);
                    return !!target && canvas === target;
                };

                const toCssPoint = (ctx, x, y) => {
                    const canvas = ctx.canvas;
                    const cssW = parseFloat(getComputedStyle(canvas).width) || canvas.clientWidth || 1;
                    const cssH = parseFloat(getComputedStyle(canvas).height) || canvas.clientHeight || 1;
                    const sx = canvas.width / cssW;
                    const sy = canvas.height / cssH;
                    let tx = x;
                    let ty = y;
                    if (typeof ctx.getTransform === 'function') {
                        const m = ctx.getTransform();
                        tx = m.a * x + m.c * y + m.e;
                        ty = m.b * x + m.d * y + m.f;
                    }
                    return { x: tx / (sx || 1), y: ty / (sy || 1) };
                };

                CanvasRenderingContext2D.prototype.clearRect = function(x, y, w, h) {
                    if (isTargetCanvas(this.canvas) && w > 200 && h > 100) {
                        window.__YUNTU_SANKEY_TEXTS = [];
                        window.__YUNTU_SANKEY_RECTS = [];
                    }
                    return origClearRect.call(this, x, y, w, h);
                };

                CanvasRenderingContext2D.prototype.fillText = function(text, x, y, maxWidth) {
                    if (isTargetCanvas(this.canvas) && typeof text === 'string' && text.trim()) {
                        const pt = toCssPoint(this, x, y);
                        window.__YUNTU_SANKEY_TEXTS.push({ text: text.trim(), x: pt.x, y: pt.y });
                    }
                    return origFillText.apply(this, arguments);
                };

                CanvasRenderingContext2D.prototype.rect = function(x, y, w, h) {
                    if (isTargetCanvas(this.canvas)) {
                        this.__yuntuLastRect = { x, y, w, h };
                    }
                    return origRect.call(this, x, y, w, h);
                };

                CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                    if (isTargetCanvas(this.canvas) && w >= 4 && w <= 40 && h >= 4) {
                        const pt = toCssPoint(this, x + w / 2, y + h / 2);
                        window.__YUNTU_SANKEY_RECTS.push({ x: pt.x, y: pt.y, w, h });
                    }
                    return origFillRect.call(this, x, y, w, h);
                };

                CanvasRenderingContext2D.prototype.fill = function(...args) {
                    if (isTargetCanvas(this.canvas) && this.__yuntuLastRect) {
                        const { x, y, w, h } = this.__yuntuLastRect;
                        this.__yuntuLastRect = null;
                        if (w >= 4 && w <= 40 && h >= 4) {
                            const pt = toCssPoint(this, x + w / 2, y + h / 2);
                            window.__YUNTU_SANKEY_RECTS.push({ x: pt.x, y: pt.y, w, h });
                        }
                    }
                    return origFill.apply(this, args);
                };
            }
            """,
            {"canvasSelector": config.PATH_GRAPH_CANVAS_SELECTOR},
        )
    except Exception as exc:
        logger.debug("[路径图] 安装 Canvas 记录 Hook 时忽略异常: %s", exc)


def wait_for_path_graph_unmasked(
    frame_or_page: FrameOrPage,
    wait_for_appear: bool = False,
    timeout_ms: int = config.TIMEOUT_LOADING_DISAPPEAR_MS,
) -> None:
    """
    等待路径图上的 mask 遮罩与转圈加载动画完全消失，并连续保持稳定无遮罩状态。

    专门解决“切换时间/词包后底层路径图仍可见，但上层覆盖半透明 mask + 转圈圈导致无法捕获/点击”的问题：
    - 当 wait_for_appear=True 时，先在短窗口内探测遮罩是否出现（避免异步请求尚未触发遮罩前就提前放行）；
    - 一旦检测到遮罩，持续轮询直至 mask/spin 彻底消失，且连续保持 MASK_STABLE_CLEAR_MS 无遮罩才返回。

    :param frame_or_page: 路径图所在的 Playwright Page 或 Frame 对象
    :param wait_for_appear: 是否先短暂探测遮罩出现（切换时间窗或词包后应传 True）
    :param timeout_ms: 等待遮罩消失的最大超时时间（毫秒）
    :return: None
    :raises TimeoutError: 超过 timeout_ms 后路径图仍被 mask/spinner 覆盖时抛出
    """
    poll_sec = max(0.05, config.MASK_POLL_INTERVAL_MS / 1000.0)
    stable_sec = max(0.1, config.MASK_STABLE_CLEAR_MS / 1000.0)

    # 阶段 1：切换时间/词包后，短窗口探测 mask/转圈是否弹出
    if wait_for_appear:
        appear_deadline = time.monotonic() + (config.TIMEOUT_LOADING_APPEAR_MS / 1000.0)
        while time.monotonic() < appear_deadline:
            state = _inspect_path_graph_mask_state(frame_or_page)
            if state.get("masked"):
                logger.info("[路径图] 检测到加载遮罩/转圈出现: %s", state.get("reason"))
                break
            time.sleep(poll_sec)

    # 阶段 2：等待遮罩完全消失并连续保持稳定消抖窗口
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    clear_since: Optional[float] = None
    last_log_ts: float = 0.0
    ever_masked = False
    last_reason = ""

    while time.monotonic() < deadline:
        state = _inspect_path_graph_mask_state(frame_or_page)
        if state.get("masked"):
            ever_masked = True
            clear_since = None
            last_reason = str(state.get("reason") or "未知加载遮罩")
            now = time.monotonic()
            if now - last_log_ts >= 3.0:
                logger.info("[路径图] 路径图仍在加载中，等待遮罩消失... (%s)", last_reason)
                last_log_ts = now
            time.sleep(poll_sec)
            continue

        now = time.monotonic()
        if clear_since is None:
            clear_since = now
        if now - clear_since >= stable_sec:
            if ever_masked:
                logger.info("[路径图] 加载遮罩与转圈已完全消失并稳定（%dms），路径图可安全交互。", config.MASK_STABLE_CLEAR_MS)
            return
        time.sleep(poll_sec)

    raise TimeoutError(
        f"等待路径图加载遮罩消失超时（>{timeout_ms}ms），当前仍被遮挡: {last_reason}"
    )


def _wait_loading_disappear(frame_or_page: FrameOrPage, timeout_ms: int = config.TIMEOUT_LOADING_DISAPPEAR_MS) -> None:
    """
    等待当前文档或 iframe 内的路径图 loading / mask 遮罩全部消失。

    :param frame_or_page: Playwright Page 或 Frame 对象
    :param timeout_ms: 等待 loading 消失的最大超时时间（毫秒）
    :return: None
    """
    wait_for_path_graph_unmasked(frame_or_page, wait_for_appear=False, timeout_ms=timeout_ms)


def _close_blocking_modal(page: Page) -> bool:
    """
    尝试关闭遮挡路径图的弹窗或对话框。

    :param page: 顶层 Playwright Page 对象
    :return: 成功关闭弹窗返回 True，未发现可关闭弹窗返回 False
    """
    for close_sel in config.MODAL_CLOSE_SELECTORS:
        try:
            btn = page.locator(close_sel).first
            if btn.is_visible(timeout=800):
                logger.info("[路径图] 检测到遮挡弹窗，尝试点击关闭按钮: %s", close_sel)
                btn.click(timeout=3000)
                return True
        except Exception:
            continue
    return False


def _check_occlusion(frame_or_page: FrameOrPage, selector: str) -> dict[str, Any]:
    """
    使用 document.elementFromPoint 检查目标元素中心点是否被其他元素遮挡。

    :param frame_or_page: 目标元素所在的 Page 或 Frame
    :param selector: 目标元素的 CSS 选择器
    :return: 包含 found、blockedBy、blockerClass、isInsideTarget 等信息的字典
    """
    try:
        return frame_or_page.evaluate(
            """
            (sel) => {
                const el = document.querySelector(sel);
                if (!el) return { found: false, blockedBy: null, blockerClass: "", isInsideTarget: false };
                const r = el.getBoundingClientRect();
                const cx = r.x + r.width / 2;
                const cy = r.y + r.height / 2;
                const top = document.elementFromPoint(cx, cy);
                if (!top) {
                    return { found: true, blockedBy: "null", blockerClass: "", isInsideTarget: false };
                }
                const isSameOrChild = (top === el) || el.contains(top);
                return {
                    found: true,
                    blockedBy: isSameOrChild ? null : top.outerHTML.slice(0, 200),
                    blockerClass: String(top.className || ""),
                    isInsideTarget: isSameOrChild,
                };
            }
            """,
            selector,
        )
    except Exception as exc:
        logger.debug("[路径图] 遮挡检查执行异常 (%s): %s", selector, exc)
        return {"found": False, "blockedBy": None, "blockerClass": "", "isInsideTarget": False}


def _check_locator_occlusion(locator: Locator) -> dict[str, Any]:
    """
    针对已解析的 Playwright Locator 执行中心点遮挡检查（无需依赖唯一 CSS 选择器）。

    :param locator: 已指向单一目标元素的 Playwright Locator
    :return: 包含 found、blockedBy、blockerClass、isInsideTarget 的字典
    """
    try:
        return locator.evaluate(
            """
            (el) => {
                const r = el.getBoundingClientRect();
                const cx = r.x + r.width / 2;
                const cy = r.y + r.height / 2;
                const top = document.elementFromPoint(cx, cy);
                if (!top) {
                    return { found: true, blockedBy: "null", blockerClass: "", isInsideTarget: false };
                }
                const isSameOrChild = (top === el) || el.contains(top);
                return {
                    found: true,
                    blockedBy: isSameOrChild ? null : top.outerHTML.slice(0, 200),
                    blockerClass: String(top.className || ""),
                    isInsideTarget: isSameOrChild,
                };
            }
            """
        )
    except Exception as exc:
        logger.debug("[路径图] Locator 遮挡检查异常: %s", exc)
        return {"found": False, "blockedBy": None, "blockerClass": "", "isInsideTarget": False}


def _click_via_iframe_coordinate_conversion(
    page: Page,
    frame: Frame,
    element_selector: str,
) -> bool:
    """
    第三层策略：在 iframe 内获取元素中心点并换算至顶层视口坐标，通过 CDP 派发真实鼠标点击。

    核心公式：
        sx = iframe_rect.w / (iframe_rect.cw or iframe_rect.w)
        sy = iframe_rect.h / (iframe_rect.ch or iframe_rect.h)
        X = round(iframe_rect.left + btn.x * sx)
        Y = round(iframe_rect.top + btn.y * sy)

    :param page: 顶层 Playwright Page 对象
    :param frame: 包含目标元素的子 Frame 对象
    :param element_selector: iframe 内部目标元素的选择器
    :return: 成功派发点击返回 True，无法获取坐标返回 False
    """
    try:
        frame_element = frame.frame_element()
    except Exception as exc:
        logger.warning("[路径图] 无法获取 iframe 宿主元素: %s", exc)
        return False

    # 1. 在 TOP frame 获取 iframe 的边界与客户区尺寸
    iframe_rect = frame_element.evaluate(
        """
        (f) => {
            const q = f.getBoundingClientRect();
            return {
                left: q.left,
                top: q.top,
                w: q.width,
                h: q.height,
                cw: f.clientWidth,
                ch: f.clientHeight,
            };
        }
        """
    )

    # 2. 在 iframe 自身的 execution context 中获取目标元素中心坐标
    btn = frame.evaluate(
        """
        (sel) => {
            const b = document.querySelector(sel);
            if (!b) return null;
            b.scrollIntoView({ block: 'center', inline: 'center' });
            const q = b.getBoundingClientRect();
            return { x: q.left + q.width / 2, y: q.top + q.height / 2 };
        }
        """,
        element_selector,
    )
    if not btn:
        logger.warning("[路径图] iframe 内未找到元素 '%s'，无法换算坐标。", element_selector)
        return False

    # 3. 换算至顶层视口坐标（考虑 iframe 边框/缩放比例）
    sx = iframe_rect["w"] / (iframe_rect["cw"] or iframe_rect["w"] or 1)
    sy = iframe_rect["h"] / (iframe_rect["ch"] or iframe_rect["h"] or 1)
    target_x = round(iframe_rect["left"] + btn["x"] * sx)
    target_y = round(iframe_rect["top"] + btn["y"] * sy)

    logger.info(
        "[路径图] iframe 坐标换算: iframe_rect=%s, btn=%s, 换算后=(%d, %d)",
        iframe_rect,
        btn,
        target_x,
        target_y,
    )

    # 4. 在顶层页面通过 CDP 派发真实鼠标事件
    page.mouse.click(target_x, target_y)
    logger.info("[路径图] 已通过顶层 CDP 坐标 (%d, %d) 完成点击。", target_x, target_y)
    return True


def _resolve_active_context(page: Page) -> FrameOrPage:
    """
    自动探测路径图位于顶层 Page 还是嵌套 iframe 中，返回实际承载路径图的上下文。

    :param page: 顶层 Playwright Page 对象
    :return: 包含路径图容器的 Page 或子 Frame 对象
    """
    for container_sel in config.PATH_GRAPH_CONTAINER_SELECTORS:
        try:
            if page.locator(container_sel).first.is_visible(timeout=500):
                return page
        except Exception:
            continue

    for frame in page.frames:
        if frame == page.main_frame:
            continue
        for container_sel in config.PATH_GRAPH_CONTAINER_SELECTORS:
            try:
                if frame.locator(container_sel).first.is_visible(timeout=500):
                    logger.info("[路径图] 检测到路径图位于 iframe 中: %s", frame.url)
                    return frame
            except Exception:
                continue

    return page


def _resolve_inner_clickable_selector(frame_or_page: FrameOrPage, outer_selector: str) -> Optional[str]:
    """
    当点击被浮窗容器自身外框遮挡时，尝试定位浮窗内部真正可点击的子节点。

    :param frame_or_page: 当前 Page 或 Frame
    :param outer_selector: 原先定位到的外层浮窗选择器
    :return: 找到的内部可点击子元素选择器，未找到返回 None
    """
    for action_sel in config.FLOATING_ACTION_SELECTORS:
        candidate = f"{outer_selector} {action_sel}"
        try:
            if frame_or_page.locator(candidate).first.is_visible(timeout=500):
                return candidate
        except Exception:
            continue
    return None


def click_floating_element(frame_or_page: FrameOrPage, element_selector: str) -> bool:
    """
    点击路径图浮窗内的目标元素，按四层策略依次执行：
    1) Playwright locator.scroll_into_view_if_needed() + locator.click()
    2) document.elementFromPoint 遮挡检测与恢复（等待 loading / 关闭弹窗 / 改点内部可点击节点）
    3) iframe 跨坐标系换算并通过顶层 CDP 派发鼠标点击
    4) 兜底 force=True 或 DOM click（显式记录日志）

    :param frame_or_page: 浮窗所在的 Playwright Page 或 Frame 对象
    :param element_selector: 浮窗内目标元素的选择器
    :return: 点击成功返回 True，所有策略均失败返回 False
    """
    top_page = _get_top_page(frame_or_page)
    timeout_ms = config.TIMEOUT_FLOATING_CLICK_MS

    logger.info("[路径图] 开始点击浮窗内元素: [%s]", element_selector)
    locator = frame_or_page.locator(element_selector).first

    try:
        locator.wait_for(state="visible", timeout=timeout_ms)
    except PlaywrightTimeoutError:
        logger.error("[路径图] 浮窗元素 [%s] 在 %dms 内未可见。", element_selector, timeout_ms)
        return False

    # -------------------- 第一层：Playwright 原生 locator.click() --------------------
    try:
        logger.info("[路径图] 滚动到浮窗元素可视区域...")
        locator.scroll_into_view_if_needed(timeout=timeout_ms)
        occlusion = _check_locator_occlusion(locator)
        if occlusion.get("blockedBy"):
            logger.warning("[路径图] 遮挡检查: 检测到遮挡者 -> %s", occlusion["blockedBy"])
        else:
            logger.info("[路径图] 遮挡检查: 未被遮挡")

        logger.info("[路径图] 浮窗元素 locator 匹配成功，执行 click()...")
        locator.click(timeout=timeout_ms)
        logger.info("[路径图] 浮窗元素 locator 匹配成功，执行 click()... 成功")
        return True
    except Exception as first_err:
        err_msg = str(first_err)
        logger.warning("[路径图] 第一层 locator.click() 失败: %s", err_msg)

        # -------------------- 第二层：遮挡检测与针对性处理 --------------------
        if "intercepts pointer events" in err_msg or "Timeout" in err_msg:
            occlusion = _check_occlusion(frame_or_page, element_selector)
            blocked_html = (occlusion.get("blockedBy") or "").lower()
            blocker_cls = (occlusion.get("blockerClass") or "").lower()
            logger.info("[路径图] 第二层遮挡诊断结果: %s", occlusion)

            # 情况 A：loading / mask / 转圈遮罩
            if any(k in blocked_html or k in blocker_cls for k in ("loading", "spin", "spinner", "mask", "overlay", "skeleton")):
                _wait_loading_disappear(frame_or_page)
                try:
                    locator.click(timeout=timeout_ms)
                    logger.info("[路径图] 等待 loading/mask 消失后重试 click()... 成功")
                    return True
                except Exception as retry_err:
                    logger.warning("[路径图] loading/mask 消失后重试失败: %s", retry_err)

            # 情况 B：弹窗遮挡
            elif any(k in blocked_html or k in blocker_cls for k in ("modal", "dialog")):
                if _close_blocking_modal(top_page):
                    try:
                        locator.click(timeout=timeout_ms)
                        logger.info("[路径图] 关闭遮挡弹窗后重试 click()... 成功")
                        return True
                    except Exception as retry_err:
                        logger.warning("[路径图] 关闭弹窗后重试失败: %s", retry_err)

            # 情况 C：被浮窗自身外层容器遮挡 -> 改为点击浮窗内部实际可点击节点
            elif any(k in blocked_html or k in blocker_cls for k in ("popover", "tooltip", "floating", "dropdown")):
                inner_sel = _resolve_inner_clickable_selector(frame_or_page, element_selector)
                if inner_sel:
                    logger.info("[路径图] 检测到浮窗外框遮挡，切换为内部可点击节点: %s", inner_sel)
                    try:
                        inner_loc = frame_or_page.locator(inner_sel).first
                        inner_loc.scroll_into_view_if_needed(timeout=timeout_ms)
                        inner_loc.click(timeout=timeout_ms)
                        logger.info("[路径图] 浮窗内部节点 click()... 成功")
                        return True
                    except Exception as inner_err:
                        logger.warning("[路径图] 浮窗内部节点 click() 失败: %s", inner_err)

    # -------------------- 第三层：iframe 坐标系换算 + CDP 顶层点击 --------------------
    if _is_child_frame(frame_or_page):
        logger.info("[路径图] 进入第三层策略：iframe 坐标换算点击...")
        try:
            if _click_via_iframe_coordinate_conversion(top_page, frame_or_page, element_selector):
                return True
        except Exception as iframe_err:
            logger.warning("[路径图] 第三层 iframe 坐标换算点击失败: %s", iframe_err)

    # -------------------- 第四层：兜底策略（force=True / DOM click） --------------------
    logger.warning("[路径图] 前三层点击均未成功，启用第四层兜底策略: [%s]", element_selector)
    try:
        locator.click(force=True, timeout=timeout_ms)
        logger.warning("[路径图] 使用了兜底点击 (force=True): [%s] -> 成功", element_selector)
        return True
    except Exception as force_err:
        logger.warning("[路径图] force=True 兜底点击失败: %s，尝试 DOM el.click()", force_err)

    try:
        locator.evaluate("el => el.click()")
        logger.warning("[路径图] 使用了兜底点击 (DOM el.click()): [%s] -> 成功", element_selector)
        return True
    except Exception as dom_err:
        logger.error("[路径图] 浮窗元素 [%s] 所有点击策略均失败: %s", element_selector, dom_err)
        return False


def _find_best_module_locator(
    ctx: FrameOrPage,
    module_name: str,
) -> Optional[Locator]:
    """
    在路径图上下文中定位指定模块，优先精确文本匹配，其次包含匹配，并记录候选数量。

    :param ctx: 路径图所在的 Page 或 Frame
    :param module_name: 模块名称，如 "直接搜索"、"达人内容"
    :return: 匹配到的单一 Locator；未找到返回 None
    """
    # 1. 优先在路径节点语义容器内查找
    for node_sel in config.PATH_NODE_SELECTORS:
        candidates = ctx.locator(node_sel).filter(has_text=module_name)
        count = candidates.count()
        if count > 0:
            chosen_idx = 0
            reason = "默认首项"
            for idx in range(count):
                try:
                    txt = (candidates.nth(idx).inner_text(timeout=1000) or "").strip()
                    if txt == module_name:
                        chosen_idx = idx
                        reason = "文本精确匹配"
                        break
                except Exception:
                    continue
            logger.info(
                "[路径图] 模块 locator (%s) 匹配到 %d 个候选，使用第 %d 个（%s）",
                node_sel,
                count,
                chosen_idx + 1,
                reason,
            )
            return candidates.nth(chosen_idx)

    # 2. 退回到语义文本匹配（精确匹配优先）
    exact_loc = ctx.get_by_text(module_name, exact=True)
    exact_count = exact_loc.count()
    if exact_count > 0:
        logger.info(
            "[路径图] 模块 locator (exact text) 匹配到 %d 个候选，使用第 1 个（文本精确匹配）",
            exact_count,
        )
        return exact_loc.first

    fuzzy_loc = ctx.get_by_text(module_name, exact=False)
    fuzzy_count = fuzzy_loc.count()
    if fuzzy_count > 0:
        logger.info(
            "[路径图] 模块 locator (fuzzy text) 匹配到 %d 个候选，使用第 1 个（文本模糊匹配）",
            fuzzy_count,
        )
        return fuzzy_loc.first

    return None


def _read_tooltip_state(ctx: FrameOrPage) -> dict[str, Any]:
    """
    读取【搜索路径图】专属浮窗 `#ToolTipsContainer` 的可见性、精确标题、完整文本及【添加路径搜索人群】按钮坐标。

    注意区分：
    - 节点浮窗：标题严格等于节点名（如 `搜索联想词`、`直接搜索`、`达人内容`、`底bar词`），内含 `添加路径搜索人群` 或 `已添加`；
    - 连线浮窗：标题形如 `达人内容-底bar词`、内容为 `流转比例`，无 `AddAudienceBtn`。

    :param ctx: Playwright Page 或 Frame 对象
    :return: 包含 visible / title / text / alreadyAdded / addBtnRect 的诊断字典
    """
    try:
        return ctx.evaluate(
            """
            ({ tooltipSel, addText, addedText }) => {
                const wrap = document.querySelector(tooltipSel);
                if (!wrap) return { visible: false, title: '', text: '', alreadyAdded: false, addBtnRect: null };
                const st = window.getComputedStyle(wrap);
                if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) {
                    return { visible: false, title: '', text: '', alreadyAdded: false, addBtnRect: null };
                }
                const wrapRect = wrap.getBoundingClientRect();
                if (wrapRect.width <= 4 || wrapRect.height <= 4) {
                    return { visible: false, title: '', text: '', alreadyAdded: false, addBtnRect: null };
                }

                const container = wrap.querySelector('#ToolTipsContainer') || wrap;
                const titleEl = container.querySelector("[class*='ChartTooltip__Title']");
                const title = titleEl ? (titleEl.innerText || titleEl.textContent || '').trim() : '';
                const text = (container.innerText || container.textContent || '').trim();

                // 查找节点浮窗内的【添加路径搜索人群】链接/按钮
                let addBtnRect = null;
                const links = container.querySelectorAll("a, button, [class*='AddAudienceBtn'] *");
                for (const el of links) {
                    const t = (el.innerText || el.textContent || '').trim();
                    if (t === addText) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 4 && r.height > 4) {
                            addBtnRect = {
                                x: r.left + r.width / 2,
                                y: r.top + r.height / 2,
                                left: r.left,
                                top: r.top,
                                width: r.width,
                                height: r.height,
                            };
                            break;
                        }
                    }
                }

                const alreadyAdded = !addBtnRect && text.includes(addedText);
                return {
                    visible: true,
                    title,
                    text,
                    alreadyAdded,
                    addBtnRect,
                };
            }
            """,
            {
                "tooltipSel": config.PATH_GRAPH_TOOLTIP_SELECTOR,
                "addText": config.FLOATING_ADD_ACTION_TEXT,
                "addedText": config.FLOATING_ALREADY_ADDED_TEXT,
            },
        )
    except Exception:
        return {"visible": False, "title": "", "text": "", "alreadyAdded": False, "addBtnRect": None}


def _collect_sankey_candidate_points(ctx: FrameOrPage, module_name: str) -> tuple[dict[str, float], list[tuple[float, float, str]]]:
    """
    获取【搜索路径图】Canvas 的视口矩形与目标节点 `module_name` 的候选悬停点列表（Canvas 内部 CSS 坐标）。

    优先级：
    1) Hook 捕获的与 `module_name` 匹配的文本坐标及其最近柱形色块中心点；
    2) Hook 捕获的所有柱形色块中心点（去重）；
    3) 基于 4 个列标题锚点（#before_content_type / #search_index / #search_channel / #after_search_exposed_content_genre）
       或 Canvas 宽度等分 4 列生成的纵向扫描网格点。
    """
    data = ctx.evaluate(
        """
        ({ canvasSel, moduleSel, moduleName }) => {
            const canvas = document.querySelector(canvasSel);
            if (!canvas) return null;
            const rect = canvas.getBoundingClientRect();
            const texts = Array.isArray(window.__YUNTU_SANKEY_TEXTS) ? window.__YUNTU_SANKEY_TEXTS : [];
            const rects = Array.isArray(window.__YUNTU_SANKEY_RECTS) ? window.__YUNTU_SANKEY_RECTS : [];

            const points = [];
            const seen = new Set();
            const pushPoint = (x, y, source) => {
                if (x < 2 || y < 2 || x > rect.width - 2 || y > rect.height - 2) return;
                const key = `${Math.round(x / 6)}_${Math.round(y / 6)}`;
                if (seen.has(key)) return;
                seen.add(key);
                points.push([x, y, source]);
            };

            // 1. 优先匹配 Hook 中记录的文本及最近矩形块
            const matchedTexts = texts.filter(t => t.text === moduleName || t.text.includes(moduleName));
            for (const t of matchedTexts) {
                let bestRect = null;
                let bestDist = Infinity;
                for (const r of rects) {
                    const dy = Math.abs(r.y - t.y);
                    const dx = Math.abs(r.x - t.x);
                    if (dy <= 30 && dx <= 120) {
                        const d = dx + dy * 2;
                        if (d < bestDist) {
                            bestDist = d;
                            bestRect = r;
                        }
                    }
                }
                if (bestRect) {
                    pushPoint(bestRect.x, bestRect.y, 'hook-matched-rect');
                }
                pushPoint(t.x, t.y, 'hook-matched-text');
                pushPoint(t.x - 16, t.y, 'hook-matched-text-left');
                pushPoint(t.x + 16, t.y, 'hook-matched-text-right');
            }

            // 2. Hook 捕获的其他柱形色块中心点
            for (const r of rects) {
                pushPoint(r.x, r.y, 'hook-rect');
            }

            // 3. 兜底：基于 4 列桑基图柱子 X 位置做纵向扫描
            const mod = document.querySelector(moduleSel);
            const colXs = [];
            if (mod) {
                const headerIds = ['before_content_type', 'search_index', 'search_channel', 'after_search_exposed_content_genre'];
                for (const id of headerIds) {
                    const h = mod.querySelector('#' + id);
                    if (h) {
                        const hr = h.getBoundingClientRect();
                        const relX = hr.left + hr.width / 2 - rect.left;
                        if (relX > 0 && relX < rect.width) {
                            colXs.push(relX);
                        }
                    }
                }
            }
            const fallbackXs = [
                10,
                rect.width * 0.33,
                rect.width * 0.66,
                rect.width - 10,
                ...colXs,
            ];
            const uniqXs = [];
            for (const x of fallbackXs) {
                if (!uniqXs.some(ux => Math.abs(ux - x) < 18)) {
                    uniqXs.push(x);
                }
            }
            for (const x of uniqXs) {
                for (let y = 18; y <= rect.height - 14; y += 22) {
                    pushPoint(x, y, 'grid-scan');
                }
            }

            return {
                rect: { left: rect.left, top: rect.top, width: rect.width, height: rect.height },
                points,
            };
        }
        """,
        {
            "canvasSel": config.PATH_GRAPH_CANVAS_SELECTOR,
            "moduleSel": config.PATH_GRAPH_MODULE_SELECTOR,
            "moduleName": module_name,
        },
    )
    if not data:
        return {}, []
    return data["rect"], [(float(x), float(y), str(src)) for x, y, src in data["points"]]


def _hover_and_click_module_tooltip(
    page: Page,
    ctx: FrameOrPage,
    module_name: str,
) -> bool:
    """
    在【搜索路径图】Canvas 上移动鼠标寻找标题严格等于 `module_name` 的节点浮窗（自动跳过如
    `达人内容-底bar词` 这类无添加按钮的连线浮窗），随后将鼠标平滑平移上浮窗并点击【添加路径搜索人群】。

    :param page: 顶层 Playwright Page 对象
    :param ctx: 路径图所在上下文（Page 或 Frame）
    :param module_name: 目标路径节点名称（如 "直接搜索"、"达人内容"、"底bar词"）
    :return: 点击成功或已为【已添加】状态返回 True，否则返回 False
    """
    canvas_rect, points = _collect_sankey_candidate_points(ctx, module_name)
    if not canvas_rect or not points:
        logger.warning("[路径图] 未能获取【搜索路径图】Canvas 区域或候选坐标点。")
        return False

    offset_x, offset_y = 0.0, 0.0
    if _is_child_frame(ctx):
        try:
            f_rect = ctx.frame_element().evaluate(
                "f => { const q = f.getBoundingClientRect(); return { left: q.left, top: q.top }; }"
            )
            offset_x = float(f_rect["left"])
            offset_y = float(f_rect["top"])
        except Exception:
            pass

    logger.info(
        "[路径图] 开始在【搜索路径图】Canvas 上移动鼠标寻找节点『%s』浮窗（候选点数=%d）...",
        module_name,
        len(points),
    )

    for idx, (cx, cy, src) in enumerate(points, start=1):
        screen_x = round(offset_x + canvas_rect["left"] + cx)
        screen_y = round(offset_y + canvas_rect["top"] + cy)
        page.mouse.move(screen_x, screen_y)
        time.sleep(0.28 if src.startswith("hook-") else 0.14)

        tip = _read_tooltip_state(ctx)
        if not tip.get("visible"):
            continue

        tip_title = str(tip.get("title") or "").strip()
        tip_text = str(tip.get("text") or "").strip()

        # 严格校验节点标题完全等于 module_name，自动跳过连线浮窗（如 "达人内容-底bar词"）
        if tip_title != module_name:
            if module_name in tip_title:
                logger.debug(
                    "[路径图] 跳过连线/非目标浮窗: title=『%s』 (目标=『%s』)",
                    tip_title,
                    module_name,
                )
            continue

        logger.info(
            "[路径图] 鼠标移至 (%d, %d) [%s, 第%d点] 精确命中节点『%s』浮窗: %s",
            screen_x,
            screen_y,
            src,
            idx,
            module_name,
            tip_text.replace("\n", " | ")[:120],
        )

        # 1. 若节点已是【已添加】状态，无需重复点击
        if tip.get("alreadyAdded"):
            logger.info(
                "[路径图] 节点『%s』当前状态为【%s】，无需重复点击，视为成功。",
                module_name,
                config.FLOATING_ALREADY_ADDED_TEXT,
            )
            return True

        add_rect = tip.get("addBtnRect")
        if not add_rect:
            # 偶发浮窗内容尚未完全渲染或仍为非节点浮窗，继续扫描其他坐标点
            logger.debug("[路径图] 浮窗标题匹配『%s』但未找到【%s】按钮，继续扫描。", module_name, config.FLOATING_ADD_ACTION_TEXT)
            continue

        # 2. 鼠标平滑平移上浮窗并点击【添加路径搜索人群】（严禁此时滚动页面，防止浮窗消失）
        btn_x = round(offset_x + float(add_rect["x"]))
        btn_y = round(offset_y + float(add_rect["y"]))
        logger.info(
            "[路径图] 正在将鼠标从节点 (%d, %d) 平滑平移至浮窗【%s】按钮 (%d, %d)...",
            screen_x,
            screen_y,
            config.FLOATING_ADD_ACTION_TEXT,
            btn_x,
            btn_y,
        )
        page.mouse.move(btn_x, btn_y, steps=12)
        time.sleep(0.18)

        # 再次确认浮窗仍在显示（若平移途中偶发偏移，重新读取当前按钮坐标）
        tip_after_move = _read_tooltip_state(ctx)
        if tip_after_move.get("visible") and tip_after_move.get("title") == module_name:
            if tip_after_move.get("alreadyAdded"):
                logger.info("[路径图] 节点『%s』已处于【%s】状态。", module_name, config.FLOATING_ALREADY_ADDED_TEXT)
                return True
            if tip_after_move.get("addBtnRect"):
                btn_x = round(offset_x + float(tip_after_move["addBtnRect"]["x"]))
                btn_y = round(offset_y + float(tip_after_move["addBtnRect"]["y"]))
                page.mouse.move(btn_x, btn_y, steps=4)
                time.sleep(0.08)

            page.mouse.click(btn_x, btn_y)
            logger.info(
                "[路径图] 已点击浮窗【%s】按钮 (%d, %d)，校验添加状态...",
                config.FLOATING_ADD_ACTION_TEXT,
                btn_x,
                btn_y,
            )
            time.sleep(0.45)

            verify_tip = _read_tooltip_state(ctx)
            if verify_tip.get("alreadyAdded"):
                logger.info("[路径图] 校验通过：节点『%s』已变为【%s】。", module_name, config.FLOATING_ALREADY_ADDED_TEXT)
                return True

            # 若浮窗仍显示【添加路径搜索人群】，再用精确 Locator 补点一次
            if verify_tip.get("visible") and verify_tip.get("addBtnRect"):
                try:
                    btn_loc = ctx.locator(config.PATH_GRAPH_TOOLTIP_ADD_BTN_SELECTOR).first
                    if btn_loc.is_visible(timeout=800):
                        btn_loc.click(timeout=3000)
                        time.sleep(0.4)
                        logger.info("[路径图] 已通过 Locator 补点【%s】成功。", config.FLOATING_ADD_ACTION_TEXT)
                        return True
                except Exception as retry_err:
                    logger.debug("[路径图] Locator 补点忽略异常: %s", retry_err)
            return True

        # 如果平移过程中浮窗意外消失，立即把鼠标挪回节点重新触发并尝试 DOM click 兜底
        logger.warning("[路径图] 鼠标平移上浮窗后浮窗消失，尝试回到节点 (%d, %d) 重新触发并点击...", screen_x, screen_y)
        page.mouse.move(screen_x, screen_y)
        time.sleep(0.28)
        tip_retry = _read_tooltip_state(ctx)
        if tip_retry.get("visible") and tip_retry.get("title") == module_name and tip_retry.get("addBtnRect"):
            try:
                btn_loc = ctx.locator(config.PATH_GRAPH_TOOLTIP_ADD_BTN_SELECTOR).first
                btn_loc.evaluate("el => el.click()")
                time.sleep(0.4)
                logger.warning("[路径图] 已通过 DOM click 兜底点击【%s】成功。", config.FLOATING_ADD_ACTION_TEXT)
                return True
            except Exception as dom_err:
                logger.warning("[路径图] DOM click 兜底失败: %s", dom_err)

    logger.error("[路径图] 扫描完 %d 个坐标点，未在【搜索路径图】Canvas 上触发节点『%s』的精确浮窗。", len(points), module_name)
    return False


def click_path_module(page: Page, module_name: str, row: dict) -> bool:
    """
    将【搜索路径图】居中显示并确认无专属遮罩后，把鼠标挪到对应路径节点等待精确节点浮窗出现，
    再将鼠标平滑平移上浮窗点击【添加路径搜索人群】（若已显示【已添加】则直接返回 True）。

    :param page: Playwright Page 对象，已导航到搜索概览 -> 搜索路径页
    :param module_name: 路径图模块名称，如 "直接搜索"、"达人内容"、"底bar词"
    :param row: 当前 xlsx 行配置字典，用于日志上下文
    :return: 点击成功或已添加返回 True，失败返回 False
    """
    keywords_label = row.get("_current_keyword_pack") or row.get("搜索词包") or "不限词包"
    logger.info("[路径图] 开始定位路径节点: %s - %s", module_name, keywords_label)

    ctx = _resolve_active_context(page)
    scroll_path_graph_to_center(ctx)
    wait_for_path_graph_unmasked(ctx, wait_for_appear=False, timeout_ms=config.TIMEOUT_LOADING_DISAPPEAR_MS)

    return _hover_and_click_module_tooltip(page, ctx, module_name)
