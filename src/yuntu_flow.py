"""
云图平台人群包自动化 - 核心业务流程编排模块。

覆盖完整取数闭环：
  搜索概览 -> 选择时间范围 -> 路径图模块与浮窗圈选 -> 人群列表 -> 添加至运算池并切换并集/交集 -> 创建人群
所有页面交互均优先采用 Playwright 语义定位（get_by_role / get_by_label / get_by_placeholder）。
"""

from __future__ import annotations

import logging
import re
import time
from datetime import date
from typing import Iterable

from playwright.sync_api import Locator, Page, TimeoutError as PlaywrightTimeoutError

import config
from browser import get_detected_user_brand
from excel_io import parse_multi_values, parse_path_graph_values
from path_graph import (
    _resolve_active_context,
    click_path_module,
    install_sankey_canvas_hook,
    scroll_path_graph_to_center,
    wait_for_path_graph_unmasked,
)

logger = logging.getLogger(__name__)


class PathGraphEmptyDataError(RuntimeError):
    """当【搜索路径图】模块在所选时间窗与搜索词包下显示【暂无数据】时抛出。"""


def _click_first_visible(page: Page, locators: Iterable, action_desc: str, timeout_ms: int = config.TIMEOUT_ELEMENT_VISIBLE_MS) -> bool:
    """
    依次尝试一组语义 Locator，点击第一个可见的元素。

    :param page: Playwright Page 对象
    :param locators: 候选 Locator 序列
    :param action_desc: 日志中展示的操作描述
    :param timeout_ms: 点击超时时间（毫秒）
    :return: 成功点击返回 True，全部不可见返回 False
    """
    for loc in locators:
        try:
            target = loc.first
            if target.is_visible(timeout=1500):
                target.scroll_into_view_if_needed(timeout=timeout_ms)
                target.click(timeout=timeout_ms)
                logger.info("[流程] %s -> 点击成功", action_desc)
                return True
        except Exception:
            continue
    return False


def _wait_path_graph_reload(page: Page, wait_for_appear: bool = True) -> None:
    """
    等待搜索概览页路径图重新加载完成，彻底避开 mask 遮罩与转圈加载动画的拦截。

    逻辑：
    1) 自动定位路径图所在上下文（顶层 Page 或子 iframe）；
    2) 调用 wait_for_path_graph_unmasked：先短窗口探测 mask/转圈出现，再持续等待
       mask/spin/pointer-events:none/半透明遮罩全部消失并连续稳定 500ms；
    3) 辅以 networkidle 状态确认接口数据已稳定返回。

    :param page: Playwright Page 对象
    :param wait_for_appear: 是否先探测遮罩出现（刚切换时间或词包后应为 True）
    :return: None
    """
    ctx = _resolve_active_context(page)
    wait_for_path_graph_unmasked(
        ctx,
        wait_for_appear=wait_for_appear,
        timeout_ms=config.TIMEOUT_LOADING_DISAPPEAR_MS,
    )
    if ctx != page:
        wait_for_path_graph_unmasked(
            page,
            wait_for_appear=False,
            timeout_ms=config.TIMEOUT_LOADING_DISAPPEAR_MS,
        )

    try:
        page.wait_for_load_state("networkidle", timeout=min(10_000, config.TIMEOUT_PATH_GRAPH_LOAD_MS))
    except Exception:
        logger.debug("[路径图] networkidle 等待超时，继续以无遮罩状态为准。")


def focus_and_wait_path_graph(page: Page, wait_for_appear: bool = True) -> None:
    """
    步骤 4：确认【搜索路径图】唯一模块存在、将其滚动到页面正中间显示，并等待其专属加载遮罩消失。

    若接口返回极快、短窗口内未捕捉到加载圈圈/遮罩，则自动确认无遮罩稳定后直接放行。

    :param page: Playwright Page 对象
    :param wait_for_appear: 刚切换筛选条件后为 True（短窗口探测专属遮罩是否弹出）
    :return: None
    :raises TimeoutError: 未找到【搜索路径图】模块或专属遮罩超时未消失时抛出
    """
    ctx = _resolve_active_context(page)
    module_loc = ctx.locator(config.PATH_GRAPH_MODULE_SELECTOR).first
    try:
        module_loc.wait_for(state="visible", timeout=config.TIMEOUT_PATH_GRAPH_LOAD_MS)
    except PlaywrightTimeoutError as exc:
        raise TimeoutError(
            f"在 {config.TIMEOUT_PATH_GRAPH_LOAD_MS}ms 内未检测到【搜索路径图】模块 ({config.PATH_GRAPH_MODULE_SELECTOR})。"
        ) from exc

    # 尽量让【搜索路径图】模块居中显示在页面中间
    scroll_path_graph_to_center(ctx)

    # 仅检测【搜索路径图】模块专属唯一遮罩；若加载极快未捕捉到转圈圈则平滑放行
    wait_for_path_graph_unmasked(
        ctx,
        wait_for_appear=wait_for_appear,
        timeout_ms=config.TIMEOUT_LOADING_DISAPPEAR_MS,
    )

    # 同时轮询等待 Canvas 出现或空态【暂无数据】出现，命中【暂无数据】时立即跳过，不干等 30 秒
    canvas_loc = ctx.locator(config.PATH_GRAPH_CANVAS_SELECTOR).first
    empty_loc = ctx.locator(config.PATH_GRAPH_EMPTY_SELECTOR).first
    empty_text_loc = ctx.locator(config.PATH_GRAPH_EMPTY_TEXT_SELECTOR).first

    deadline = time.monotonic() + (config.TIMEOUT_PATH_GRAPH_LOAD_MS / 1000.0)
    while time.monotonic() < deadline:
        try:
            if empty_loc.is_visible(timeout=200) or empty_text_loc.is_visible(timeout=200):
                empty_txt = ""
                try:
                    empty_txt = (empty_text_loc.inner_text(timeout=500) or "").strip()
                except Exception:
                    empty_txt = "暂无数据"
                raise PathGraphEmptyDataError(f"搜索路径图显示【{empty_txt or '暂无数据'}】")
        except PathGraphEmptyDataError:
            raise
        except Exception:
            pass

        try:
            if canvas_loc.is_visible(timeout=200):
                logger.info("[路径图] 【搜索路径图】模块已居中且加载完成，准备移动鼠标触发浮窗。")
                return
        except Exception:
            pass

        time.sleep(0.25)

    raise TimeoutError(
        f"在 {config.TIMEOUT_PATH_GRAPH_LOAD_MS}ms 内未检测到【搜索路径图】Canvas ({config.PATH_GRAPH_CANVAS_SELECTOR})。"
    )


def _wait_path_graph_ready(page: Page) -> None:
    """
    兼容旧调用：居中显示【搜索路径图】并确认其专属遮罩已消失。

    :param page: Playwright Page 对象
    :return: None
    """
    focus_and_wait_path_graph(page, wait_for_appear=False)


def _dismiss_react_tour_if_present(page: Page) -> None:
    """
    若首次进入搜索概览页弹出 `#___reactour` 新手指引遮罩，自动尝试点击关闭。

    :param page: Playwright Page 对象
    :return: None
    """
    for sel in config.REACT_TOUR_CLOSE_SELECTORS:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=800):
                btn.click(timeout=3000)
                logger.info("[导航] 已关闭新手指引弹窗: %s", sel)
                return
        except Exception:
            continue


def goto_search_overview(page: Page) -> None:
    """
    进入【搜索概览 -> 搜索路径】页面，并等待顶部筛选栏（类目、时间窗）就绪。

    注意：此处不提前阻塞等待路径图加载，严格按「类目 -> 日期类型与时间窗 -> 关键词 -> 聚焦路径图等加载」顺序执行。

    :param page: 已登录的 Playwright Page 对象
    :return: None
    :raises RuntimeError: 页面未能成功跳转至搜索概览页或未能切换到搜索路径 Tab 时抛出
    """
    logger.info("[导航] 正在进入【搜索概览】页面（当前 URL: %s）...", page.url)

    current_url = page.url or ""
    if config.YUNTU_SEARCH_OVERVIEW_PATH not in current_url:
        logger.info("[导航] 直接跳转至【搜索概览】目标 URL: %s", config.YUNTU_SEARCH_OVERVIEW_URL)
        page.goto(config.YUNTU_SEARCH_OVERVIEW_URL, wait_until="domcontentloaded", timeout=30_000)
        try:
            page.wait_for_url(f"**{config.YUNTU_SEARCH_OVERVIEW_PATH}**", timeout=15_000)
        except PlaywrightTimeoutError as exc:
            raise RuntimeError(
                f"跳转【搜索概览】失败，当前 URL 仍为: {page.url}"
            ) from exc
        logger.info("[导航] 已成功跳转至【搜索概览】页面: %s", page.url)
    else:
        logger.info("[导航] 当前已位于【搜索概览】页面。")

    _dismiss_react_tour_if_present(page)

    # 确保切换到【搜索路径】Tab（使用全页唯一选择器）
    search_path_tab = page.locator(config.TAB_SEARCH_PATH_SELECTOR).first
    try:
        search_path_tab.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(
            f"未能定位【搜索路径】Tab（选择器: {config.TAB_SEARCH_PATH_SELECTOR}），当前 URL: {page.url}"
        ) from exc

    is_active = False
    try:
        is_active = bool(
            search_path_tab.evaluate(
                "el => !!el.closest('.search-tab-bar-item-active')"
            )
        )
    except Exception:
        is_active = False

    if not is_active:
        logger.info("[导航] 当前未处于【搜索路径】Tab，点击切换...")
        search_path_tab.scroll_into_view_if_needed(timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
        search_path_tab.click(timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
    else:
        logger.info("[导航] 当前已处于【搜索路径】Tab。")

    # 等待顶部时间窗根控件出现，确认筛选栏已可操作
    page.locator(config.DATE_PICKER_ROOT_SELECTOR).first.wait_for(
        state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS
    )
    # 静默挂载桑基图 Canvas 绘制记录 Hook，便于后续重绘后直接拿到节点坐标
    install_sankey_canvas_hook(page)
    logger.info("[导航] 【搜索概览 -> 搜索路径】筛选栏已就绪。")


def select_category(page: Page, row: dict) -> None:
    """
    步骤 1：选择行业类目（基于全页唯一的 `.search-cascader.inputName` 控件）。

    - 若 Excel 行配置了 `类目` 列，或 `config.DEFAULT_CATEGORY` 非空且与当前页面类目不同，则展开级联选择；
    - 若均未配置，则确认类目控件可见并沿用页面当前已选类目。

    :param page: 已位于搜索路径页的 Playwright Page 对象
    :param row: 当前 xlsx 行配置字典
    :return: None
    """
    target_category = (str(row.get("类目", "")).strip() or config.DEFAULT_CATEGORY.strip())
    cat_input = page.locator(config.CATEGORY_INPUT_SELECTOR).first
    try:
        cat_input.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
    except PlaywrightTimeoutError:
        logger.warning("[类目] 未检测到行业类目控件 (%s)，跳过类目选择。", config.CATEGORY_INPUT_SELECTOR)
        return

    current_cat = (cat_input.input_value(timeout=3000) or "").strip()
    if not target_category:
        row["_effective_category"] = current_cat
        logger.info("[类目] 未指定目标类目，保持当前页面类目: 『%s』", current_cat or "(空)")
        return

    if current_cat == target_category:
        row["_effective_category"] = current_cat
        logger.info("[类目] 当前行业类目已是『%s』，无需切换。", current_cat)
        return

    logger.info("[类目] 开始切换行业类目: 『%s』 -> 『%s』", current_cat, target_category)
    trigger = page.locator(f"{config.CATEGORY_CASCADER_SELECTOR} .search-popper-trigger").first
    trigger.scroll_into_view_if_needed(timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
    trigger.click(timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)

    levels = [p.strip() for p in re.split(r"[/|>]+", target_category) if p.strip()]
    for level_name in levels:
        opt_candidates = [
            page.locator(".search-popover-show").get_by_text(level_name, exact=True),
            page.locator(".search-popover-show").get_by_text(level_name, exact=False),
        ]
        if not _click_first_visible(page, opt_candidates, f"选择类目层级『{level_name}』"):
            raise RuntimeError(f"未能定位行业类目选项: 『{level_name}』（完整目标: {target_category}）")

    updated_cat = (cat_input.input_value(timeout=3000) or "").strip()
    row["_effective_category"] = updated_cat or target_category
    logger.info("[类目] 类目选择完成，当前值: 『%s』", row["_effective_category"])


def _parse_iso_date(date_str: str) -> date:
    """
    解析 YYYY-MM-DD 格式日期字符串。

    :param date_str: 日期字符串，例如 "2026-11-01"
    :return: datetime.date 对象
    """
    m = re.match(r"^\s*(\d{4})-(\d{1,2})-(\d{1,2})\s*$", date_str)
    if not m:
        raise ValueError(f"日期格式非法（期望 YYYY-MM-DD）: {date_str!r}")
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _read_calendar_view_ym(view_loc: Locator) -> tuple[int, int]:
    """
    读取日历面板（左/右视图）标题中的 (年份, 月份)。

    DOM 结构参考 old_ver/元素/搜索路径-日历.txt：
      <div class="search-date-title search-date-date">
        <span class="search-date-title-item search-date-date">2026年</span>
        <span class="search-date-title-item search-date-date">11月</span>
      </div>
    """
    title_items = view_loc.locator(".search-date-title-item")
    texts = [t.strip() for t in title_items.all_inner_texts()]
    combined = "".join(texts)
    m = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月", combined)
    if not m:
        raise RuntimeError(f"未能解析日历面板年月标题: {combined!r}")
    return int(m.group(1)), int(m.group(2))


def _pick_calendar_date(popup: Locator, target: date) -> None:
    """
    在已展开的 `.oc-search-daterange-picker__pop` 双月日历弹窗中翻页并点选目标日期。

    :param popup: 日历弹窗 Locator
    :param target: 目标日期（datetime.date）
    :return: None
    """
    left_view = popup.locator(".search-date-view.search-date-position-start").first
    right_view = popup.locator(".search-date-view.search-date-position-end").first
    target_ym = (target.year, target.month)

    matched_view: Locator | None = None
    for _ in range(48):
        left_ym = _read_calendar_view_ym(left_view)
        right_ym = _read_calendar_view_ym(right_view)

        if target_ym == left_ym:
            matched_view = left_view
            break
        if target_ym == right_ym:
            matched_view = right_view
            break

        if target_ym < left_ym:
            diff_months = (left_ym[0] - target_ym[0]) * 12 + (left_ym[1] - target_ym[1])
            btn_sel = ".search-date-nav-prev .search-icon-double-left" if diff_months >= 12 else ".search-date-nav-prev .search-icon-left"
            left_view.locator(btn_sel).first.click(timeout=5000)
        else:
            diff_months = (target_ym[0] - right_ym[0]) * 12 + (target_ym[1] - right_ym[1])
            btn_sel = ".search-date-nav-next .search-icon-double-right" if diff_months >= 12 else ".search-date-nav-next .search-icon-right"
            right_view.locator(btn_sel).first.click(timeout=5000)

    if matched_view is None:
        raise RuntimeError(f"日历翻页超过上限，未能定位到目标月份: {target.year}-{target.month:02d}")

    # 仅匹配当月且非禁用的日期单元格（排除上月/下月灰显格子）
    day_cells = matched_view.locator(
        ".search-date-item:not(.search-date-grid-prev):not(.search-date-grid-next):not(.search-date-disabled)"
    )
    day_text = str(target.day)
    target_cell = day_cells.filter(has_text=re.compile(rf"^\s*{re.escape(day_text)}\s*$")).first
    try:
        target_cell.wait_for(state="visible", timeout=5000)
        target_cell.click(timeout=5000)
        logger.info("[时间窗] 已在日历中点选日期: %s", target.isoformat())
    except Exception as exc:
        raise RuntimeError(f"未能在日历中点击目标日期 {target.isoformat()}: {exc}") from exc


def select_time_range(page: Page, row: dict, wait_graph: bool = False) -> None:
    """
    步骤 2：根据当前 xlsx 行配置在搜索概览页选择日期类型与时间窗（近7天 / 近30天 / 自定义起止日期）。

    所有选择器均以全页唯一的 `[data-auto-id="yuntu-yuntu-date-picker"]` 为锚点，
    避免与页面上其他同属性 `oc-select` / `oc-date-range-picker` 冲突。

    :param page: 已位于搜索概览页的 Playwright Page 对象
    :param row: 当前 xlsx 行配置字典，包含 时间窗 / 开始时间 / 结束时间
    :param wait_graph: 是否在此处立即等待路径图重载（默认 False，待选完关键词后再统一聚焦路径图等加载）
    :return: None
    """
    time_window = row.get("时间窗", "").strip()
    start_date_str = row.get("开始时间", "").strip()
    end_date_str = row.get("结束时间", "").strip()

    logger.info(
        "[时间窗] 开始选择时间范围: 时间窗=%s, 开始=%s, 结束=%s",
        time_window,
        start_date_str or "-",
        end_date_str or "-",
    )

    date_picker = page.locator(config.DATE_PICKER_ROOT_SELECTOR).first
    try:
        date_picker.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(
            f"未能定位时间窗根控件 ({config.DATE_PICKER_ROOT_SELECTOR})，当前 URL: {page.url}"
        ) from exc

    # 1. 选择左侧时间窗类型（近7天 / 近30天 / 自定义）
    date_type_select = page.locator(config.DATE_TYPE_SELECT_SELECTOR).first
    date_type_input = date_type_select.locator("input.search-input").first
    date_type_input.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)

    current_type = (date_type_input.input_value(timeout=3000) or "").strip()
    logger.info("[时间窗] 当前时间窗类型控件值: 『%s』，目标: 『%s』", current_type, time_window)

    type_changed = False
    if current_type != time_window:
        trigger = date_type_select.locator(".search-popper-trigger").first
        trigger.scroll_into_view_if_needed(timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
        trigger.click(timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)

        # 在当前展开的可见下拉弹窗中选择精确匹配文本的选项
        option_candidates = [
            page.locator(".search-popover-show .search-select-option").filter(
                has_text=re.compile(rf"^\s*{re.escape(time_window)}\s*$")
            ),
            page.locator(".search-popover-show [role='option']").filter(
                has_text=re.compile(rf"^\s*{re.escape(time_window)}\s*$")
            ),
            page.locator(".search-popover-show").get_by_text(time_window, exact=True),
        ]
        if not _click_first_visible(page, option_candidates, f"在时间窗下拉中选择『{time_window}』"):
            raise RuntimeError(f"展开时间窗下拉后未能找到选项: 『{time_window}』")

        new_type = (date_type_input.input_value(timeout=3000) or "").strip()
        logger.info("[时间窗] 切换后时间窗类型控件值: 『%s』", new_type)
        type_changed = True
    else:
        logger.info("[时间窗] 当前时间窗类型已是『%s』，无需重复切换下拉项。", time_window)

    # 2. 若为“自定义”，点击右侧只读日期范围输入框，在双月日历弹窗中选择开始与结束日期
    range_changed = False
    if time_window == "自定义":
        if not start_date_str or not end_date_str:
            raise ValueError("时间窗为『自定义』时，开始时间与结束时间均不能为空。")

        start_dt = _parse_iso_date(start_date_str)
        end_dt = _parse_iso_date(end_date_str)
        if start_dt > end_dt:
            raise ValueError(f"自定义开始时间 ({start_date_str}) 不能晚于结束时间 ({end_date_str})。")

        range_picker = page.locator(config.DATE_RANGE_PICKER_SELECTOR).first
        range_input = range_picker.locator("input.search-input").first
        range_input.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)

        current_range = (range_input.input_value(timeout=3000) or "").strip()
        expected_range_compact = f"{start_dt.isoformat()}~{end_dt.isoformat()}"
        current_range_compact = re.sub(r"\s+", "", current_range)
        logger.info(
            "[时间窗] 当前日期范围控件值: 『%s』，目标: 『%s ~ %s』",
            current_range,
            start_dt.isoformat(),
            end_dt.isoformat(),
        )

        if current_range_compact == expected_range_compact:
            logger.info("[时间窗] 当前自定义日期范围已与目标一致，无需重复点选日历。")
        else:
            range_trigger = range_picker.locator(".search-popper-trigger").first
            range_trigger.scroll_into_view_if_needed(timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
            range_trigger.click(timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)

            popup = page.locator(config.DATE_RANGE_POPUP_SELECTOR).first
            try:
                popup.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
            except PlaywrightTimeoutError as exc:
                raise RuntimeError(
                    f"点击自定义日期输入框后未检测到日历弹窗 ({config.DATE_RANGE_POPUP_SELECTOR})"
                ) from exc

            _pick_calendar_date(popup, start_dt)
            _pick_calendar_date(popup, end_dt)

            updated_range = (range_input.input_value(timeout=3000) or "").strip()
            logger.info("[时间窗] 日历点选后日期范围控件值: 『%s』", updated_range)
            if start_dt.isoformat() not in updated_range or end_dt.isoformat() not in updated_range:
                logger.warning(
                    "[时间窗] 日期范围控件值『%s』与预期『%s ~ %s』不完全一致，请留意页面日期可选上限。",
                    updated_range,
                    start_dt.isoformat(),
                    end_dt.isoformat(),
                )
            range_changed = True

    # 记录页面当前实际生效的起止日期（同时兼容近7天/近30天/自定义），供后续人群夹条件精准匹配
    try:
        actual_range = (
            page.locator(config.DATE_RANGE_PICKER_SELECTOR)
            .first.locator("input.search-input")
            .first.input_value(timeout=2000)
            or ""
        ).strip()
        m_range = re.search(r"(\d{4}-\d{2}-\d{2})\s*[~～-]\s*(\d{4}-\d{2}-\d{2})", actual_range)
        if m_range:
            row["_effective_start_date"] = m_range.group(1)
            row["_effective_end_date"] = m_range.group(2)
        elif start_date_str and end_date_str:
            row["_effective_start_date"] = start_date_str
            row["_effective_end_date"] = end_date_str
    except Exception:
        if start_date_str and end_date_str:
            row["_effective_start_date"] = start_date_str
            row["_effective_end_date"] = end_date_str

    if wait_graph:
        focus_and_wait_path_graph(page, wait_for_appear=(type_changed or range_changed))
    logger.info(
        "[时间窗] 时间范围『%s』选择完成（生效区间: %s ~ %s）。",
        time_window,
        row.get("_effective_start_date") or start_date_str or "-",
        row.get("_effective_end_date") or end_date_str or "-",
    )


def goto_crowd_list(page: Page) -> None:
    """
    直接跳转至【新建人群 -> 人群夹】页面，选中【人群夹】页签并等待人群夹表格加载完成。

    :param page: Playwright Page 对象
    :return: None
    """
    logger.info("[导航] 正在跳转至【新建人群 -> 人群夹】页面: %s", config.YUNTU_CROWD_CREATE_URL)
    page.goto(config.YUNTU_CROWD_CREATE_URL, wait_until="domcontentloaded", timeout=30_000)
    try:
        page.wait_for_url(f"**{config.YUNTU_CROWD_CREATE_PATH}**", timeout=15_000)
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(f"跳转【新建人群】页面失败，当前 URL: {page.url}") from exc

    # 确保选中【人群夹】页签
    folder_tab = page.locator(config.CROWD_FOLDER_TAB_SELECTOR).first
    try:
        folder_tab.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(
            f"未能定位【人群夹】页签 ({config.CROWD_FOLDER_TAB_SELECTOR})"
        ) from exc

    is_active = False
    try:
        is_active = bool(
            folder_tab.evaluate("el => el.classList.contains('yuntu_analysis-tab-bar-item-active')")
        )
    except Exception:
        is_active = False

    if not is_active:
        logger.info("[导航] 当前未选中【人群夹】页签，点击切换...")
        folder_tab.click(timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
    else:
        logger.info("[导航] 当前已选中【人群夹】页签。")

    try:
        page.locator(config.CROWD_FOLDER_TABLE_SELECTOR).first.wait_for(
            state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS
        )
        page.locator(config.CROWD_FOLDER_ROW_SELECTOR).first.wait_for(
            state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS
        )
        logger.info("[导航] 【人群夹】列表表格已加载就绪。")
    except PlaywrightTimeoutError:
        logger.warning("[导航] 等待人群夹表格行超时，请确认人群夹中是否已有数据。")


def _resolve_keyword_pack(row: dict) -> str:
    """
    获取当前 xlsx 行配置的单个搜索词包（搜索词包为单选，不可多选；留空返回空串）。

    :param row: 当前 xlsx 行配置字典
    :return: 单个搜索词包名称字符串
    """
    cached = row.get("搜索词包列表")
    if isinstance(cached, list) and cached:
        return str(cached[0]).strip()
    parts = parse_multi_values(str(row.get("搜索词包", "")))
    return parts[0] if parts else ""


def _resolve_keyword_packs(row: dict) -> list[str]:
    """
    兼容接口：返回包含 0 或 1 个搜索词包的列表（搜索词包仅支持单选）。

    :param row: 当前 xlsx 行配置字典
    :return: 至多包含 1 个元素的列表
    """
    kw = _resolve_keyword_pack(row)
    return [kw] if kw else []


def _resolve_target_modules(row: dict) -> list[str]:
    """
    根据 xlsx 行的『搜索路径图』字段解析需要依次点击的多个路径图模块列表。

    :param row: 当前 xlsx 行配置字典
    :return: 待点击的模块名称列表
    """
    cached = row.get("搜索路径图列表")
    if isinstance(cached, list) and cached:
        return [str(x).strip() for x in cached if str(x).strip()]
    return parse_path_graph_values(str(row.get("搜索路径图", "")))


def _read_keyword_pack_table_snapshot(page: Page) -> tuple[str, list[str]]:
    """
    读取自定义搜索词包弹窗中 `tbody.search-Table-Body` 的当前文本快照与词包名称列表，
    用于搜索前后对比判断表格结果是否已刷新并稳定。

    :param page: Playwright Page 对象
    :return: (完整 tbody 文本快照, 当前所有 radio 标签文本列表)
    """
    try:
        data = page.evaluate(
            """
            (tbodySel) => {
                const tb = document.querySelector(tbodySel);
                if (!tb) return { text: '', labels: [] };
                const labels = Array.from(tb.querySelectorAll('.search-radio-label'))
                    .map(el => (el.innerText || el.textContent || '').trim())
                    .filter(Boolean);
                const text = (tb.innerText || tb.textContent || '').trim();
                return { text, labels };
            }
            """,
            config.KEYWORD_PACK_MODAL_TBODY_SELECTOR,
        )
        return str(data.get("text", "")), list(data.get("labels", []))
    except Exception:
        return "", []


def _wait_keyword_pack_search_settled(
    page: Page,
    keyword_pack: str,
    before_text: str,
    timeout_sec: float = 8.0,
) -> list[str]:
    """
    点击词包弹窗搜索按钮后，通过前后表格内容对比 + 连续稳定消抖等待搜索结果加载完成。

    策略：
    - 持续轮询 `tbody.search-Table-Body` 的文本与词包标签列表；
    - 一旦内容相对 `before_text` 发生变化，要求内容连续稳定 400ms 后返回；
    - 若搜索前后内容本来就一致（例如目标词包已在首屏），等待至少 1.2s 且目标词包已出现并稳定 400ms 后返回。

    :param page: Playwright Page 对象
    :param keyword_pack: 目标搜索词包名称
    :param before_text: 点击搜索按钮前的 tbody 文本快照
    :param timeout_sec: 最大等待秒数
    :return: 稳定后表格中可见的词包标签文本列表
    """
    start_ts = time.monotonic()
    deadline = start_ts + timeout_sec
    changed = False
    last_text: str | None = None
    stable_since: float | None = None
    last_labels: list[str] = []

    while time.monotonic() < deadline:
        cur_text, cur_labels = _read_keyword_pack_table_snapshot(page)
        last_labels = cur_labels
        now = time.monotonic()

        if cur_text != before_text:
            changed = True

        if cur_text == last_text:
            if stable_since is None:
                stable_since = now
        else:
            last_text = cur_text
            stable_since = now

        has_target = any(lbl == keyword_pack or keyword_pack in lbl for lbl in cur_labels)
        stable_elapsed = now - (stable_since or now)

        # 情况 1：表格内容已相对搜索前发生变化，且非空并连续稳定 400ms
        if changed and cur_text and stable_elapsed >= 0.4:
            logger.info(
                "[搜索词包] 检测到词包列表已刷新并稳定（耗时 %.2fs，当前展示 %d 条）",
                now - start_ts,
                len(cur_labels),
            )
            return cur_labels

        # 情况 2：搜索前后表格本身已包含目标词包（未变化），等待 1.2s 防止接口延迟后稳定放行
        if not changed and has_target and (now - start_ts) >= 1.2 and stable_elapsed >= 0.4:
            logger.info(
                "[搜索词包] 词包列表稳定且已包含目标词包『%s』（耗时 %.2fs，当前展示 %d 条）",
                keyword_pack,
                now - start_ts,
                len(cur_labels),
            )
            return cur_labels

        time.sleep(0.2)

    logger.warning(
        "[搜索词包] 等待词包搜索结果稳定超时（%.1fs），当前展示 %d 条: %s",
        timeout_sec,
        len(last_labels),
        last_labels[:5],
    )
    return last_labels


def _select_keyword_pack(page: Page, keyword_pack: str, wait_graph: bool = False) -> None:
    """
    步骤 3：在【搜索概览 -> 搜索路径】页通过【自定义搜索词包】弹窗搜索并选中指定词包。

    完整流程：
    1) 点击全页唯一的【自定义搜索词包】按钮打开弹窗（若弹窗尚未打开）；
    2) 记录 `tbody.search-Table-Body` 搜索前快照；
    3) 在 `input[placeholder="请输入进行搜索"]` 输入词包名并点击搜索按钮；
    4) 通过前后表格快照对比 + 稳定消抖等待搜索结果加载完成；
    5) 在 `tbody.search-Table-Body` 中定位目标行并点击 `.search-radio-circle.search-radio-circle-size-md`；
    6) 若弹窗底部存在【确定/确认】按钮则点击并等待弹窗关闭，避免遮挡后续路径图。

    :param page: 已位于搜索路径页的 Playwright Page 对象
    :param keyword_pack: 单个搜索词包名称（例如 "示例词包+A"）
    :param wait_graph: 是否在函数内立即聚焦路径图并等待加载（默认 False，由上层统一调用 focus_and_wait_path_graph）
    :return: None
    """
    logger.info("[搜索词包] 开始选择搜索词包: 『%s』", keyword_pack)

    search_input = page.locator(config.KEYWORD_PACK_MODAL_SEARCH_INPUT_SELECTOR).first
    # 1. 若自定义搜索词包弹窗尚未打开，则点击【自定义搜索词包】按钮打开
    if not search_input.is_visible(timeout=800):
        open_btn = page.locator(config.KEYWORD_PACK_BTN_SELECTOR).first
        try:
            open_btn.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
            open_btn.scroll_into_view_if_needed(timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
            open_btn.click(timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
            logger.info("[搜索词包] 已点击【自定义搜索词包】按钮，等待弹窗打开...")
        except PlaywrightTimeoutError as exc:
            raise RuntimeError(
                f"未能定位【自定义搜索词包】按钮 ({config.KEYWORD_PACK_BTN_SELECTOR})"
            ) from exc

        try:
            search_input.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
        except PlaywrightTimeoutError as exc:
            raise RuntimeError(
                f"点击【自定义搜索词包】后未检测到弹窗搜索框 ({config.KEYWORD_PACK_MODAL_SEARCH_INPUT_SELECTOR})"
            ) from exc

    # 等待弹窗内表格 tbody 出现，记录搜索前快照用于前后对比保护
    tbody = page.locator(config.KEYWORD_PACK_MODAL_TBODY_SELECTOR).first
    try:
        tbody.wait_for(state="visible", timeout=5000)
    except PlaywrightTimeoutError:
        logger.debug("[搜索词包] 搜索前 tbody 尚未可见，将以空快照进行前后对比。")
    before_text, _ = _read_keyword_pack_table_snapshot(page)

    # 2. 在弹窗搜索框中彻底清空旧搜索词（置空），再输入全新词包名并点击搜索按钮
    search_input.click(timeout=5000)
    prev_val = (search_input.input_value(timeout=2000) or "").strip()
    if prev_val:
        logger.info("[搜索词包] 清空弹窗搜索框原有内容: 『%s』", prev_val)
    search_input.press("Control+A")
    search_input.press("Backspace")
    search_input.fill("")
    search_input.fill(keyword_pack)
    logger.info("[搜索词包] 已在弹窗搜索框输入: 『%s』", keyword_pack)

    search_btn = page.locator(config.KEYWORD_PACK_MODAL_SEARCH_BTN_SELECTOR).first
    try:
        search_btn.wait_for(state="visible", timeout=5000)
        search_btn.click(timeout=5000)
        logger.info("[搜索词包] 已点击词包弹窗搜索按钮，等待搜索结果加载...")
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(
            f"未能定位词包弹窗搜索按钮 ({config.KEYWORD_PACK_MODAL_SEARCH_BTN_SELECTOR})"
        ) from exc

    # 3. 通过前后表格快照对比等待搜索结果加载稳定
    visible_labels = _wait_keyword_pack_search_settled(page, keyword_pack, before_text)

    # 4. 在 tbody.search-Table-Body 中定位目标词包行（优先精确匹配 .search-radio-label）
    rows_loc = page.locator(config.KEYWORD_PACK_MODAL_ROW_SELECTOR)
    target_row: Locator | None = None

    exact_rows = rows_loc.filter(
        has=page.locator(".search-radio-label", has_text=re.compile(rf"^\s*{re.escape(keyword_pack)}\s*$"))
    )
    if exact_rows.count() > 0:
        target_row = exact_rows.first
        logger.info("[搜索词包] 在表格中精确匹配到词包行: 『%s』", keyword_pack)
    else:
        fuzzy_rows = rows_loc.filter(has_text=keyword_pack)
        if fuzzy_rows.count() > 0:
            target_row = fuzzy_rows.first
            logger.info("[搜索词包] 在表格中包含匹配到词包行: 『%s』", keyword_pack)

    if target_row is None:
        raise RuntimeError(
            f"在自定义搜索词包弹窗中搜索『{keyword_pack}』后未找到匹配行（当前展示: {visible_labels[:5]}）"
        )

    # 点击目标行的 radio 圆圈（search-radio-circle search-radio-circle-size-md）
    radio_circle = target_row.locator(config.KEYWORD_PACK_MODAL_RADIO_CIRCLE_SELECTOR).first
    radio_circle.wait_for(state="visible", timeout=5000)
    radio_circle.scroll_into_view_if_needed(timeout=5000)
    radio_circle.click(timeout=5000)

    # 二次确认该行 label.search-radio 已进入选中态（如未选中则补点 label）
    try:
        is_checked = bool(
            target_row.locator("label.search-radio").first.evaluate(
                "el => el.classList.contains('search-radio-checked') || !!(el.querySelector('input') && el.querySelector('input').checked)"
            )
        )
        if not is_checked:
            logger.debug("[搜索词包] 点击 radio 圆圈后未检测到 checked 状态，补点 label.search-radio")
            target_row.locator("label.search-radio").first.click(timeout=5000)
    except Exception:
        pass
    logger.info("[搜索词包] 已勾选词包单选框: 『%s』", keyword_pack)

    # 5. 点击弹窗右下角唯一【查询】按钮使搜索词包生效并触发路径图加载
    query_btn = page.locator(config.KEYWORD_PACK_MODAL_QUERY_BTN_SELECTOR).first
    try:
        query_btn.wait_for(state="visible", timeout=5000)
        query_btn.scroll_into_view_if_needed(timeout=5000)
        query_btn.click(timeout=5000)
        logger.info("[搜索词包] 已点击弹窗右下角【查询】按钮，等待弹窗关闭...")
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(
            f"未能定位词包弹窗右下角【查询】按钮 ({config.KEYWORD_PACK_MODAL_QUERY_BTN_SELECTOR})"
        ) from exc

    try:
        search_input.wait_for(state="hidden", timeout=8000)
        logger.info("[搜索词包] 自定义搜索词包弹窗已关闭。")
    except PlaywrightTimeoutError:
        logger.warning("[搜索词包] 点击【查询】后弹窗尚未完全隐藏，继续后续步骤。")

    if wait_graph:
        focus_and_wait_path_graph(page, wait_for_appear=True)
    logger.info("[搜索词包] 搜索词包『%s』已查询生效。", keyword_pack)


def _build_expected_folder_conditions(row: dict) -> tuple[str, str, dict[str, str]]:
    """
    构造当前行在【人群夹】表格中期望匹配的人群条件：
    - 类目（如 `个护清洁（日化）`）
    - 账号/品牌名（与登录检测读取 `#userWrapper` 绑定）
    - 每个搜索路径模块对应的条件文本：`【品牌搜索】搜索路径图-{开始日期}~{结束日期}全部{模块名}搜索人群`

    :param row: 当前 xlsx 行配置字典
    :return: (类目, 品牌名, {模块名: 期望条件文本})
    """
    category = (
        str(row.get("_effective_category") or "").strip()
        or str(row.get("类目") or "").strip()
        or config.DEFAULT_CATEGORY.strip()
        or "个护清洁（日化）"
    )
    user_brand = get_detected_user_brand().strip()
    start_date = (
        str(row.get("_effective_start_date") or "").strip()
        or str(row.get("开始时间") or "").strip()
    )
    end_date = (
        str(row.get("_effective_end_date") or "").strip()
        or str(row.get("结束时间") or "").strip()
    )
    modules = _resolve_target_modules(row)
    module_conditions: dict[str, str] = {}
    for mod in modules:
        module_conditions[mod] = f"【品牌搜索】搜索路径图-{start_date}~{end_date}全部{mod}搜索人群"
    return category, user_brand, module_conditions


def _read_crowd_folder_rows_info(page: Page) -> list[dict]:
    """
    从上往下读取【人群夹】表格（`.yuntu_analysis-Table`）每一行的创建时间与完整人群条件文本。

    :param page: Playwright Page 对象
    :return: 行信息列表，每项包含 index / createdTime / conditionText
    """
    try:
        return page.evaluate(
            """
            (rowSel) => {
                const rows = Array.from(document.querySelectorAll(rowSel));
                return rows.map((tr, index) => {
                    const tds = Array.from(tr.querySelectorAll('td'));
                    const createdTime = tds[1] ? (tds[1].innerText || tds[1].textContent || '').trim() : '';
                    const condTd = tds[3] || tr;
                    const condText = (condTd.innerText || condTd.textContent || '').replace(/\\s+/g, ' ').trim();
                    const condCompact = condText.replace(/\\s+/g, '');
                    return { index, createdTime, condText, condCompact };
                });
            }
            """,
            config.CROWD_FOLDER_ROW_SELECTOR,
        )
    except Exception as exc:
        logger.warning("[人群夹] 读取人群夹表格行信息异常: %s", exc)
        return []


def add_to_operation_pool(page: Page, row: dict) -> None:
    """
    在【新建人群 -> 人群夹】页从上往下扫描人群夹表格，按精确三段条件：
      类目 + userWrapper绑定品牌名 + 【品牌搜索】搜索路径图-{start}~{end}全部{路径}搜索人群
    将匹配的人群逐一点击【添加】加入运算池，并记录已添加行信息供创建人群后批量删除。

    运算池默认即为【池内取并集】，因此仅当配置为“交集”时才点击【池内取交集】。

    :param page: 已位于新建人群 -> 人群夹页的 Playwright Page 对象
    :param row: 当前 xlsx 行配置字典
    :return: None
    """
    category, user_brand, module_conditions = _build_expected_folder_conditions(row)
    target_pool_mode = (row.get("运算池", config.DEFAULT_OPERATION_POOL) or config.DEFAULT_OPERATION_POOL).strip()

    logger.info(
        "[运算池] 开始按人群夹条件匹配并添加至运算池: 类目=『%s』, 品牌=『%s』, 目标路径数=%d, 运算方式=『%s』",
        category,
        user_brand,
        len(module_conditions),
        target_pool_mode,
    )
    for mod, cond in module_conditions.items():
        logger.info("[运算池]   期望条件 [%s]: %s + %s + %s", mod, category, user_brand, cond)

    rows_info = _read_crowd_folder_rows_info(page)
    rows_loc = page.locator(config.CROWD_FOLDER_ROW_SELECTOR)
    logger.info("[运算池] 人群夹当前共读取到 %d 行，从上往下匹配...", len(rows_info))

    pending_modules = list(module_conditions.keys())
    added_records: list[dict] = []
    used_row_indices: set[int] = set()

    for info in rows_info:
        if not pending_modules:
            break
        row_idx = int(info["index"])
        if row_idx in used_row_indices:
            continue
        cond_compact = str(info.get("condCompact") or "")
        cat_compact = re.sub(r"\s+", "", category)
        brand_compact = re.sub(r"\s+", "", user_brand)

        if cat_compact not in cond_compact or brand_compact not in cond_compact:
            continue

        matched_mod = None
        for mod in pending_modules:
            expected_cond_compact = re.sub(r"\s+", "", module_conditions[mod])
            if expected_cond_compact in cond_compact:
                matched_mod = mod
                break

        if not matched_mod:
            continue

        tr_loc = rows_loc.nth(row_idx)
        # 严格定位操作列（aria-colindex=6）中精确文本为“添加”的叶子 span，避免命中外层 operateBtnGroup 误点“删除”
        add_btn = tr_loc.locator(config.CROWD_FOLDER_ROW_ADD_BTN_SELECTOR).filter(
            has_text=re.compile(r"^\s*添加\s*$")
        ).first
        add_btn.wait_for(state="visible", timeout=5000)
        add_btn.scroll_into_view_if_needed(timeout=5000)
        add_btn.click(timeout=5000)
        time.sleep(0.4)

        logger.info(
            "[运算池] 已从人群夹第 %d 行（创建时间=%s）点击【添加】 -> 模块『%s』",
            row_idx + 1,
            info.get("createdTime") or "-",
            matched_mod,
        )
        added_records.append(
            {
                "module": matched_mod,
                "createdTime": str(info.get("createdTime") or ""),
                "condCompact": cond_compact,
                "expectedCondCompact": re.sub(r"\s+", "", module_conditions[matched_mod]),
            }
        )
        used_row_indices.add(row_idx)
        pending_modules.remove(matched_mod)

    row["_added_folder_rows"] = added_records

    if not added_records:
        raise RuntimeError(
            f"在人群夹中未找到任何满足条件的人群行（类目={category}, 品牌={user_brand}, 路径={list(module_conditions.keys())}）。"
        )

    if pending_modules:
        logger.warning(
            "[运算池] 部分路径模块未在当前页人群夹中匹配到: %s（已成功添加 %d/%d）",
            pending_modules,
            len(added_records),
            len(module_conditions),
        )
    else:
        logger.info("[运算池] 全部 %d 个目标路径人群均已成功加入运算池。", len(added_records))

    # 运算池默认即为“池内取并集”，因此仅当目标为“交集”时才切换为“池内取交集”
    checked_pool_text = ""
    try:
        checked_el = page.locator(".packet-radio-group .packet-radio-filled-checked").first
        if checked_el.is_visible(timeout=3000):
            checked_pool_text = (checked_el.inner_text(timeout=2000) or "").strip()
    except Exception:
        pass
    logger.info("[运算池] 检查当前运算池选中状态: 『%s』 | 目标配置: 『%s』", checked_pool_text or "(未读取到)", target_pool_mode)

    if target_pool_mode == "交集":
        if "交集" in checked_pool_text:
            logger.info("[运算池] 当前已是【池内取交集】，无需重复点击。")
        else:
            logger.info("[运算池] 配置为『交集』，点击切换为【池内取交集】...")
            intersect_btn = page.locator(config.POOL_INTERSECT_RADIO_SELECTOR).first
            try:
                intersect_btn.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
                intersect_btn.scroll_into_view_if_needed(timeout=5000)
                intersect_btn.click(timeout=5000)
                time.sleep(0.3)
                logger.info("[运算池] 已成功切换为【池内取交集】。")
            except PlaywrightTimeoutError as exc:
                raise RuntimeError(
                    f"未能定位【池内取交集】按钮 ({config.POOL_INTERSECT_RADIO_SELECTOR})"
                ) from exc
    else:
        if checked_pool_text and "并集" not in checked_pool_text:
            logger.info("[运算池] 当前为『%s』，点击切换回【池内取并集】...", checked_pool_text)
            union_btn = page.locator(config.POOL_UNION_RADIO_SELECTOR).first
            union_btn.wait_for(state="visible", timeout=5000)
            union_btn.click(timeout=5000)
            time.sleep(0.3)
            logger.info("[运算池] 已切换为【池内取并集】。")
        else:
            logger.info("[运算池] 配置为『%s』，确认当前已是【池内取并集】，无需切换。", target_pool_mode)


def create_crowd(page: Page, name: str) -> bool:
    """
    点击右侧【创建人群】按钮，在确认新建弹窗中输入人群名称并点击【确定】，等待创建成功。

    :param page: Playwright Page 对象
    :param name: 本次要创建的人群包名称（弹窗上限 30 字）
    :return: 创建成功返回 True，失败返回 False
    """
    crowd_name = (name or "").strip()
    if len(crowd_name) > 30:
        logger.warning("[创建人群] 人群名称『%s』超过 30 字限制，将截断为前 30 字。", crowd_name)
        crowd_name = crowd_name[:30]

    logger.info("[创建人群] 开始创建人群包: 『%s』", crowd_name)

    create_btn = page.locator(config.CREATE_CROWD_BTN_SELECTOR).first
    try:
        create_btn.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
        create_btn.scroll_into_view_if_needed(timeout=5000)
        create_btn.click(timeout=5000)
        logger.info("[创建人群] 已点击【创建人群】按钮，等待确认新建弹窗...")
    except PlaywrightTimeoutError:
        logger.error("[创建人群] 未找到【创建人群】按钮 (%s)。", config.CREATE_CROWD_BTN_SELECTOR)
        return False

    name_input = page.locator(config.CREATE_CROWD_NAME_INPUT_SELECTOR).first
    try:
        name_input.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
        name_input.click(timeout=5000)
        name_input.press("Control+A")
        name_input.press("Backspace")
        name_input.fill(crowd_name)
        logger.info("[创建人群] 已填写人群名称: 『%s』", crowd_name)
    except PlaywrightTimeoutError:
        logger.error("[创建人群] 未能定位人群名称输入框 (%s)。", config.CREATE_CROWD_NAME_INPUT_SELECTOR)
        return False

    confirm_btn = page.locator(config.CREATE_CROWD_CONFIRM_BTN_SELECTOR).first
    try:
        confirm_btn.wait_for(state="visible", timeout=5000)
        confirm_btn.click(timeout=5000)
        logger.info("[创建人群] 已点击确认新建弹窗【确定】按钮，等待提交完成...")
    except PlaywrightTimeoutError:
        logger.error("[创建人群] 未能定位确认新建弹窗【确定】按钮 (%s)。", config.CREATE_CROWD_CONFIRM_BTN_SELECTOR)
        return False

    # 等待弹窗关闭或出现成功提示
    try:
        name_input.wait_for(state="hidden", timeout=config.TIMEOUT_TOAST_SUCCESS_MS)
        logger.info("[创建人群] 确认新建弹窗已关闭，人群『%s』创建提交成功。", crowd_name)
        time.sleep(0.8)
        return True
    except PlaywrightTimeoutError:
        pass

    success_toast = page.get_by_text(re.compile("创建成功|生成成功|提交成功|成功")).first
    try:
        success_toast.wait_for(state="visible", timeout=5000)
        logger.info("[创建人群] 检测到创建成功提示，人群『%s』创建完成。", crowd_name)
        return True
    except PlaywrightTimeoutError:
        logger.error("[创建人群] 未检测到人群『%s』创建成功的明确信号。", crowd_name)
        return False


def delete_added_crowd_folders(page: Page, row: dict) -> int:
    """
    创建完人群包后，清理刚才添加到运算池的那几条人群夹：
      勾选对应人群夹复选框 -> 点击【批量操作】 -> 点击【删除】 -> 点击确认弹窗【确定】。

    :param page: Playwright Page 对象
    :param row: 当前 xlsx 行配置字典（读取 `row["_added_folder_rows"]`）
    :return: 成功勾选并触发批量删除的条数
    """
    added_records = row.get("_added_folder_rows") or []
    if not added_records:
        logger.info("[清理人群夹] 本次没有记录到新增使用的人群夹，跳过删除。")
        return 0

    logger.info("[清理人群夹] 开始批量删除本次使用的 %d 条人群夹...", len(added_records))

    # 若创建人群后页面发生跳转，则重新进入【新建人群 -> 人群夹】
    if config.YUNTU_CROWD_CREATE_PATH not in (page.url or ""):
        goto_crowd_list(page)
    else:
        folder_tab = page.locator(config.CROWD_FOLDER_TAB_SELECTOR).first
        if folder_tab.is_visible(timeout=3000):
            try:
                if not folder_tab.evaluate("el => el.classList.contains('yuntu_analysis-tab-bar-item-active')"):
                    folder_tab.click(timeout=5000)
            except Exception:
                pass

    page.locator(config.CROWD_FOLDER_ROW_SELECTOR).first.wait_for(
        state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS
    )

    rows_info = _read_crowd_folder_rows_info(page)
    rows_loc = page.locator(config.CROWD_FOLDER_ROW_SELECTOR)

    remaining = list(added_records)
    checked_count = 0

    for info in rows_info:
        if not remaining:
            break
        row_idx = int(info["index"])
        cur_time = str(info.get("createdTime") or "")
        cur_cond = str(info.get("condCompact") or "")

        matched_rec = None
        for rec in remaining:
            time_ok = (not rec.get("createdTime")) or (rec["createdTime"] == cur_time)
            cond_ok = rec["expectedCondCompact"] in cur_cond
            if time_ok and cond_ok:
                matched_rec = rec
                break

        if not matched_rec:
            continue

        tr_loc = rows_loc.nth(row_idx)
        checkbox = tr_loc.locator(config.CROWD_FOLDER_ROW_CHECKBOX_SELECTOR).first
        checkbox.wait_for(state="visible", timeout=5000)
        checkbox.scroll_into_view_if_needed(timeout=5000)
        # 仅在未勾选时点击，避免取消勾选
        try:
            already_checked = bool(
                checkbox.evaluate(
                    "el => el.classList.contains('yuntu_analysis-checkbox-checked') || !!(el.querySelector('input') && el.querySelector('input').checked)"
                )
            )
        except Exception:
            already_checked = False
        if not already_checked:
            checkbox.click(timeout=5000)
        checked_count += 1
        remaining.remove(matched_rec)
        logger.info(
            "[清理人群夹] 已勾选第 %d 行人群夹（创建时间=%s，模块=%s）",
            row_idx + 1,
            cur_time or "-",
            matched_rec.get("module"),
        )

    if checked_count == 0:
        logger.warning("[清理人群夹] 未能在当前人群夹列表中找到待删除的行，跳过批量删除。")
        return 0

    # 点击【批量操作】展开下拉菜单
    batch_trigger = page.locator(config.BATCH_ACTION_TRIGGER_SELECTOR).first
    batch_trigger.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
    batch_trigger.scroll_into_view_if_needed(timeout=5000)
    batch_trigger.click(timeout=5000)
    logger.info("[清理人群夹] 已点击【批量操作】，等待下拉【删除】选项...")

    delete_option_candidates = [
        page.locator(".yuntu_analysis-popover-show").get_by_text("删除", exact=True),
        page.locator("[class*='popover-show'], [class*='dropdown']").get_by_text("删除", exact=True),
    ]
    if not _click_first_visible(page, delete_option_candidates, "在批量操作下拉中点击【删除】", timeout_ms=5000):
        raise RuntimeError("点击【批量操作】后未能定位下拉中的【删除】选项。")

    # 等待【确认删除人群夹？】弹窗出现并点击【确定】
    confirm_modal = page.locator(config.BATCH_DELETE_CONFIRM_MODAL_SELECTOR).first
    confirm_modal.wait_for(state="visible", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
    ok_btn = page.locator(config.BATCH_DELETE_CONFIRM_OK_BTN_SELECTOR).first
    ok_btn.wait_for(state="visible", timeout=5000)
    ok_btn.click(timeout=5000)
    logger.info("[清理人群夹] 已点击删除确认弹窗【确定】按钮，等待删除完成...")

    try:
        confirm_modal.wait_for(state="hidden", timeout=config.TIMEOUT_ELEMENT_VISIBLE_MS)
    except PlaywrightTimeoutError:
        logger.warning("[清理人群夹] 删除确认弹窗未在超时内隐藏，继续后续流程。")

    time.sleep(0.5)
    logger.info("[清理人群夹] 已成功批量删除 %d 条已使用的人群夹。", checked_count)
    return checked_count


def process_one_row(page: Page, row: dict) -> bool:
    """
    执行单行 xlsx 配置对应的完整人群包取数、创建与人群夹清理流程。

    :param page: 已登录的 Playwright Page 对象
    :param row: 当前 xlsx 行配置字典
    :return: 本行人群包创建成功返回 True，失败返回 False
    """
    row_idx = row.get("_row_index", "?")
    crowd_name = row.get("人群名字", "<未命名>")
    row["_fail_reason"] = ""
    logger.info("================ 开始处理第 %s 行：%s ================", row_idx, crowd_name)

    try:
        # 0. 进入搜索概览 -> 搜索路径页（仅等待顶部筛选栏就绪）
        goto_search_overview(page)

        # 1. 先选类目
        select_category(page, row)

        # 2. 再选日期类型和时间窗
        select_time_range(page, row, wait_graph=False)

        # 3. 再选单个搜索词包（单选）-> 聚焦【搜索路径图】至页面正中间并等待专属遮罩消失 -> 鼠标移过去点浮窗【添加路径搜索人群】
        keyword_pack = _resolve_keyword_pack(row)
        modules = _resolve_target_modules(row)
        logger.info(
            "[流程] 本行待处理配置 -> 搜索词包(单选): %s | 搜索路径图: %s",
            keyword_pack or "不限词包",
            modules,
        )

        if keyword_pack:
            _select_keyword_pack(page, keyword_pack, wait_graph=False)
        focus_and_wait_path_graph(page, wait_for_appear=True)
        row_ctx = {**row, "_current_keyword_pack": keyword_pack} if keyword_pack else row
        for module_name in modules:
            ok = click_path_module(page, module_name, row_ctx)
            if not ok:
                raise RuntimeError(
                    f"搜索词包『{keyword_pack or '不限词包'}』下的路径图模块『{module_name}』或其浮窗点击失败。"
                )

        # 4. 跳转新建人群 -> 人群夹
        goto_crowd_list(page)

        # 5. 从上往下匹配人群夹条件添加到运算池，并按需切换交集（默认并集无需切换）
        add_to_operation_pool(page, row)

        # 6. 创建人群并等待成功
        created = create_crowd(page, crowd_name)
        if not created:
            raise RuntimeError(f"人群『{crowd_name}』创建未返回成功状态。")

        # 7. 创建完成后批量删除刚才使用的人群夹
        delete_added_crowd_folders(page, row)

        logger.info("================ 第 %s 行处理成功：%s ================", row_idx, crowd_name)
        return True
    except PathGraphEmptyDataError as empty_exc:
        row["_fail_reason"] = str(empty_exc)
        logger.warning(
            "================ 第 %s 行已跳过（%s）：%s，继续处理下一个人群 ================",
            row_idx,
            crowd_name,
            empty_exc,
        )
        return False
    except Exception as exc:
        row["_fail_reason"] = str(exc)
        logger.exception("================ 第 %s 行处理失败（%s）：%s ================", row_idx, crowd_name, exc)
        return False
