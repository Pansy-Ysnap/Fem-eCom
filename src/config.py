"""
云图平台人群包自动化 - 全局配置模块。

集中管理 Chrome 远程调试参数、超时时间、Excel 路径、日志配置及页面语义定位配置。
本文件不包含任何账号、密码或 Token 等敏感信息。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

# ==============================================================================
# 项目根目录与外部用户配置文件（config.yaml）加载
# 所有路径均基于项目根目录自动解析（相对路径），禁止写死绝对路径
# ==============================================================================
BASE_DIR: Path = Path(__file__).resolve().parent.parent
USER_CONFIG_YAML_PATH: Path = BASE_DIR / "config.yaml"


def _parse_simple_yaml_fallback(text: str) -> dict[str, Any]:
    """
    轻量零依赖 YAML 键值解析兜底（当环境未安装 PyYAML 时自动启用），
    支持基础 `key: value`、行内注释 `# ...`、引号字符串、整数、浮点数与布尔值。
    """
    result: dict[str, Any] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, raw_val = line.split(":", 1)
        key = key.strip()
        val = raw_val.strip()
        if not key:
            continue

        # 去掉引号外行内注释
        if val and val[0] in ("'", '"'):
            quote = val[0]
            end_idx = val.find(quote, 1)
            if end_idx != -1:
                result[key] = val[1:end_idx]
                continue
        elif " #" in val:
            val = val.split(" #", 1)[0].strip()

        low = val.lower()
        if low in ("null", "none", "~", ""):
            result[key] = ""
        elif low == "true":
            result[key] = True
        elif low == "false":
            result[key] = False
        else:
            try:
                result[key] = int(val)
            except ValueError:
                try:
                    result[key] = float(val)
                except ValueError:
                    result[key] = val.strip("'\"")
    return result


def _load_user_config(yaml_path: Path = USER_CONFIG_YAML_PATH) -> dict[str, Any]:
    """
    从项目根目录读取 config.yaml 用户配置；文件不存在时返回空字典（使用内置默认值）。
    """
    if not yaml_path.is_file():
        return {}
    text = yaml_path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(text)
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return _parse_simple_yaml_fallback(text)


def _resolve_rel_path(value: Any, default_rel: str) -> str:
    """
    将 config.yaml 中的相对路径解析为基于 BASE_DIR 的路径；若显式配置为空字符串则返回空串。
    """
    if value is None:
        return str(BASE_DIR / default_rel)
    s = str(value).strip()
    if not s:
        return ""
    p = Path(s)
    return str(p if p.is_absolute() else (BASE_DIR / p))


_USER_CFG: dict[str, Any] = _load_user_config()

# 用户可配置参数（优先读取 config.yaml，未配置时使用下方默认值）
CDP_PORT: int = int(_USER_CFG.get("cdp_port", 9993))
LOGIN_EXPECTED_USER_TEXT: str = str(_USER_CFG.get("login_expected_user_text", "")).strip()
DEFAULT_CATEGORY: str = str(_USER_CFG.get("default_category", "")).strip()

CONFIG_XLSX_PATH: str = _resolve_rel_path(_USER_CFG.get("config_xlsx"), "人群包配置.xlsx")
LATEST_LOG_FILE_PATH: str = _resolve_rel_path(_USER_CFG.get("latest_log_file"), "latest_run.log")
LOG_FILE_PATH: str = LATEST_LOG_FILE_PATH

# ==============================================================================
# Chrome 远程调试（CDP）配置（全部使用环境变量或相对路径，无硬编码绝对路径）
# ==============================================================================
def _discover_chrome_candidates() -> tuple[str, ...]:
    """
    通过系统环境变量与 PATH 动态探测本机 Chrome 可执行文件候选路径，避免硬编码盘符路径。
    """
    candidates: list[str] = []
    which_chrome = shutil.which("chrome") or shutil.which("chrome.exe")
    if which_chrome:
        candidates.append(which_chrome)
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env_key, "").strip()
        if base:
            candidates.append(str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))
    # 去重保序
    seen: set[str] = set()
    result: list[str] = []
    for p in candidates:
        norm = os.path.normcase(os.path.normpath(p))
        if norm not in seen:
            seen.add(norm)
            result.append(p)
    return tuple(result)


CHROME_EXECUTABLE_CANDIDATES: tuple[str, ...] = _discover_chrome_candidates()
DEFAULT_CDP_PORT: int = CDP_PORT
DEFAULT_CDP_URL: str = f"http://127.0.0.1:{CDP_PORT}"
# 独立 Chrome 用户数据目录（相对项目根目录，便携可移植，避免指向 Chrome 默认 User Data）
DEFAULT_PROFILE_DIR: str = _resolve_rel_path(_USER_CFG.get("profile_dir"), ".chrome_profile")

# 禁止指向 Chrome 默认用户数据目录，避免远程调试端口被拒绝
FORBIDDEN_DEFAULT_PROFILE_SUBSTR: str = os.path.join("Google", "Chrome", "User Data")

# ==============================================================================
# 可配置超时时间与轮询间隔
# ==============================================================================
TIMEOUT_PATH_GRAPH_LOAD_MS: int = 30_000      # 路径图容器及节点加载超时（默认 30 秒）
TIMEOUT_FLOATING_CLICK_MS: int = 15_000       # 路径图模块与浮窗点击超时（默认 15 秒）
TIMEOUT_ELEMENT_VISIBLE_MS: int = 15_000      # 通用元素等待可见超时（默认 15 秒）
TIMEOUT_LOADING_APPEAR_MS: int = 1_500        # 切换筛选后等待路径图专属遮罩出现的短探测窗口（加载极快未捕捉到则直接放行）
TIMEOUT_LOADING_DISAPPEAR_MS: int = 35_000    # 等待路径图专属遮罩完全消失的超时
MASK_STABLE_CLEAR_MS: int = 500               # 遮罩消失后需连续保持无遮罩的稳定消抖时间（毫秒）
MASK_POLL_INTERVAL_MS: int = 200              # 遮罩状态轮询间隔（毫秒）
TIMEOUT_TOAST_SUCCESS_MS: int = 15_000        # 创建人群后等待成功提示的超时
TIMEOUT_LOGIN_CHECK_MS: int = 6_000           # 单次检测右上角 #userWrapper 的超时
LOGIN_POLL_INTERVAL_SEC: float = float(_USER_CFG.get("login_poll_interval_sec", 8.0))
LOGIN_POLL_TIMEOUT_SEC: float = float(_USER_CFG.get("login_poll_timeout_sec", 600.0))

# ==============================================================================
# 云图目标页面 URL（广告主 ID 从本地 config.yaml 读取）
# ==============================================================================
YUNTU_ADVERTISER_ID: str = str(_USER_CFG.get("yuntu_advertiser_id") or "").strip()
_YUNTU_ORIGIN: str = "https://yuntu.oceanengine.com"
YUNTU_SEARCH_OVERVIEW_PATH: str = "/yuntu_brand/ecom/search/brand"
YUNTU_CROWD_CREATE_PATH: str = "/yuntu_brand/ecom/analysis/audience/create"
YUNTU_SEARCH_OVERVIEW_URL: str = f"{_YUNTU_ORIGIN}{YUNTU_SEARCH_OVERVIEW_PATH}?aadvid={YUNTU_ADVERTISER_ID}"
YUNTU_CROWD_CREATE_URL: str = f"{_YUNTU_ORIGIN}{YUNTU_CROWD_CREATE_PATH}?aadvid={YUNTU_ADVERTISER_ID}&init_tab=3"

# ==============================================================================
# Excel 配置表规范
# ==============================================================================
EXCEL_COLUMNS: tuple[str, ...] = (
    "人群名字",
    "时间窗",
    "开始时间",
    "结束时间",
    "共计X天",
    "搜索词包",
    "搜索路径图",
    "运算池",
)

TIME_WINDOW_OPTIONS: tuple[str, ...] = ("近7天", "近30天", "自定义")
PATH_GRAPH_OPTIONS: tuple[str, ...] = ("直接搜索", "达人内容", "全部路径")
DEFAULT_ALL_PATH_MODULES: tuple[str, ...] = ("直接搜索", "达人内容")
# 多值分隔符（严禁包含 +，因为单个搜索词包名称本身可能含 +）
MULTI_VALUE_SEPARATORS_REGEX: str = r"[,，、;；|/\r\n]+"
OPERATION_POOL_OPTIONS: tuple[str, ...] = ("并集", "交集")
DEFAULT_OPERATION_POOL: str = "并集"

# ==============================================================================
# 页面语义定位配置（以 old_ver\元素\整个搜索路径页面的元素.txt 为基准，优先取全页唯一属性）
# ==============================================================================
LOGIN_USER_WRAPPER_SELECTOR: str = "#userWrapper"
LOGIN_INDICATOR_SELECTORS: tuple[str, ...] = (
    "#userWrapper",
)

# 导航与页面唯一控件选择器
NAV_SEARCH_OVERVIEW_SELECTOR: str = "[data-log-name='导航菜单点击'][data-log-payload='搜索概览']"
NAV_CROWD_LIST_SELECTOR: str = "[data-log-name='导航菜单点击'][data-log-payload='人群列表']"
NAV_SEARCH_OVERVIEW_TEXTS: tuple[str, ...] = ("搜索概览",)
NAV_CROWD_LIST_TEXTS: tuple[str, ...] = ("人群列表", "人群管理")

# 搜索概览页 -> 搜索路径 Tab（全页唯一）
TAB_OC_TABS_SELECTOR: str = "[data-auto-id='oc-tabs']"
TAB_SEARCH_PATH_SELECTOR: str = "[data-auto-id='oc-tabs'] [data-log-name='tab_click'][data-log-value='搜索路径']"

# 行业类目级联选择器（全页唯一）
CATEGORY_CASCADER_SELECTOR: str = ".search-cascader.inputName"
CATEGORY_INPUT_SELECTOR: str = ".search-cascader.inputName input[placeholder='请选择行业类目']"

# 时间窗与自定义日历控件（以全页唯一的 data-auto-id="yuntu-yuntu-date-picker" 为锚点）
DATE_PICKER_ROOT_SELECTOR: str = "[data-auto-id='yuntu-yuntu-date-picker']"
DATE_TYPE_SELECT_SELECTOR: str = "[data-auto-id='yuntu-yuntu-date-picker'] [data-auto-id='oc-select']"
DATE_RANGE_PICKER_SELECTOR: str = "[data-auto-id='yuntu-yuntu-date-picker'] [data-auto-id='oc-date-range-picker']"
DATE_RANGE_POPUP_SELECTOR: str = ".oc-search-daterange-picker__pop.search-popover-show"

# 搜索词包与关键词控件（全页唯一）
KEYWORD_PACK_BTN_SELECTOR: str = "[data-log-name='button_click'][data-log-value='自定义搜索词包按钮']"
KEYWORD_SEARCH_INPUT_SELECTOR: str = "input[placeholder='请输入关键词']"

# 自定义搜索词包弹窗内唯一控件
KEYWORD_PACK_MODAL_SEARCH_INPUT_SELECTOR: str = "input[placeholder='请输入进行搜索']"
KEYWORD_PACK_MODAL_SEARCH_BTN_SELECTOR: str = (
    "button[data-log-name='button_click'][data-log-label='自定义搜索词包操作'][data-log-value='搜索']"
)
KEYWORD_PACK_MODAL_QUERY_BTN_SELECTOR: str = (
    "button[data-log-name='button_click'][data-log-label='自定义搜索词包操作'][data-log-value='查询']"
)
KEYWORD_PACK_MODAL_TBODY_SELECTOR: str = "tbody.search-Table-Body"
KEYWORD_PACK_MODAL_ROW_SELECTOR: str = "tbody.search-Table-Body tr.search-Table-Row"
KEYWORD_PACK_MODAL_RADIO_CIRCLE_SELECTOR: str = ".search-radio-circle.search-radio-circle-size-md"

# ==============================================================================
# 新建人群 -> 人群夹 / 运算池 / 创建人群 / 批量删除人群夹 唯一控件选择器
# ==============================================================================
CROWD_FOLDER_TAB_SELECTOR: str = ".yuntu_analysis-tab-bar-container .yuntu_analysis-tab-bar-item:has-text('人群夹')"
CROWD_FOLDER_TABLE_SELECTOR: str = ".yuntu_analysis-Table"
CROWD_FOLDER_ROW_SELECTOR: str = ".yuntu_analysis-Table tbody tr.yuntu_analysis-Table-Row"
CROWD_FOLDER_ROW_CHECKBOX_SELECTOR: str = "label.yuntu_analysis-checkbox"
# 注意：必须带连字符 operateBtn- 且直指叶子 span，严禁匹配外层父容器 operateBtnGroup-（否则中心点会误点到【删除】）
CROWD_FOLDER_ROW_ADD_BTN_SELECTOR: str = "td[aria-colindex='6'] [class*='operateBtn-'] > span"

POOL_UNION_RADIO_SELECTOR: str = ".packet-radio-group .packet-radio-filled:has-text('池内取并集')"
POOL_INTERSECT_RADIO_SELECTOR: str = ".packet-radio-group .packet-radio-filled:has-text('池内取交集')"
CREATE_CROWD_BTN_SELECTOR: str = "button.packet-btn.packet-btn-type-primary:has-text('创建人群')"
CREATE_CROWD_NAME_INPUT_SELECTOR: str = "input[placeholder='请输入人群名称，不超过30字']"
CREATE_CROWD_CONFIRM_BTN_SELECTOR: str = "button.packet-btn.packet-btn-type-primary:has-text('确定')"

BATCH_ACTION_TRIGGER_SELECTOR: str = ".yuntu_analysis-input-inner__wrapper:has-text('批量操作')"
BATCH_DELETE_CONFIRM_MODAL_SELECTOR: str = ".yuntu_analysis-confirm.yuntu_analysis-modal-show"
BATCH_DELETE_CONFIRM_OK_BTN_SELECTOR: str = (
    ".yuntu_analysis-confirm.yuntu_analysis-modal-show button.yuntu_analysis-confirm-ok"
)

# 新手引导弹窗关闭按钮（兼容首次进入搜索概览页弹出的 reactour）
REACT_TOUR_CLOSE_SELECTORS: tuple[str, ...] = (
    "#___reactour [class*='modal-footer'] > div:nth-child(2) > div",
    "#___reactour button:has-text('知道了')",
    "#___reactour button:has-text('跳过')",
)

# 【搜索路径图】模块唯一属性（严禁使用宽泛近似属性）
PATH_GRAPH_MODULE_SELECTOR: str = "[data-log-name='module'][data-log-module='搜索路径图']"
PATH_GRAPH_CANVAS_SELECTOR: str = (
    "[data-log-name='module'][data-log-module='搜索路径图'] .lightcharts-container canvas"
)
PATH_GRAPH_EMPTY_SELECTOR: str = (
    "[data-log-name='module'][data-log-module='搜索路径图'] .search-yuntu-empty"
)
PATH_GRAPH_EMPTY_TEXT_SELECTOR: str = (
    "[data-log-name='module'][data-log-module='搜索路径图'] .search-yuntu-empty-text"
)
PATH_GRAPH_TOOLTIP_SELECTOR: str = (
    "[data-log-name='module'][data-log-module='搜索路径图'] .lightcharts-tooltip"
)
PATH_GRAPH_TOOLTIP_CONTAINER_SELECTOR: str = (
    "[data-log-name='module'][data-log-module='搜索路径图'] .lightcharts-tooltip #ToolTipsContainer"
)
PATH_GRAPH_TOOLTIP_TITLE_SELECTOR: str = (
    "[data-log-name='module'][data-log-module='搜索路径图'] .lightcharts-tooltip #ToolTipsContainer [class*='ChartTooltip__Title']"
)
PATH_GRAPH_TOOLTIP_ADD_BTN_SELECTOR: str = (
    "[data-log-name='module'][data-log-module='搜索路径图'] .lightcharts-tooltip #ToolTipsContainer a:has-text('添加路径搜索人群')"
)

PATH_GRAPH_CONTAINER_SELECTORS: tuple[str, ...] = (
    "[data-log-name='module'][data-log-module='搜索路径图'] .lightcharts-container",
    "[data-log-name='module'][data-log-module='搜索路径图']",
)

PATH_NODE_SELECTORS: tuple[str, ...] = (
    "[data-log-name='module'][data-log-module='搜索路径图'] [class*='path-node']",
)

FLOATING_POPOVER_SELECTORS: tuple[str, ...] = (
    "[data-log-name='module'][data-log-module='搜索路径图'] .lightcharts-tooltip",
)

FLOATING_ACTION_SELECTORS: tuple[str, ...] = (
    "#ToolTipsContainer a:has-text('添加路径搜索人群')",
    "a.byted-link:has-text('添加路径搜索人群')",
)
FLOATING_ADD_ACTION_TEXT: str = "添加路径搜索人群"
FLOATING_ALREADY_ADDED_TEXT: str = "已添加"

# 【搜索路径图】模块专属遮罩唯一选择器（严禁使用 [class*='loading'] / [class*='spin'] 等近似模糊匹配，
# 避免误命中常驻外层容器 <div class="search-loading search-loading-block">）
LOADING_MASK_SELECTORS: tuple[str, ...] = (
    "[data-log-name='module'][data-log-module='搜索路径图'] .search-loading-mask.search-loading-mask-show",
    "[data-log-name='module'][data-log-module='搜索路径图'] .search-loading-wrapper-show",
)

MODAL_CLOSE_SELECTORS: tuple[str, ...] = (
    "[role='dialog'] button[aria-label*='关闭']",
    "[role='dialog'] button[aria-label*='Close']",
    "[class*='modal'] [class*='close']",
)

IFRAME_CANDIDATE_SELECTORS: tuple[str, ...] = (
    "iframe[src*='yuntu']",
    "iframe[src*='search']",
    "iframe",
)
