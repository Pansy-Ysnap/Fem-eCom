"""
云图平台人群包自动化 - 浏览器启动与 CDP 接管模块。

严格采用“独立 Profile 启动 Chrome + 远程调试端口接管 + 用户手动登录”模式：
- 不使用无头模式（headless）
- 不在脚本内存储、读取或传输任何账号密码
- 连接 CDP 前自动设置 NO_PROXY 防止系统代理劫持导致 502 错误
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Optional

from playwright.sync_api import Browser, Page, Playwright, sync_playwright

import config

logger = logging.getLogger(__name__)

# 保存当前活跃的 Playwright 与 Browser 引用，防止函数返回后被垃圾回收断开连接
_ACTIVE_PLAYWRIGHT: Optional[Playwright] = None
_ACTIVE_BROWSER: Optional[Browser] = None
# 缓存登录态检测时从右上角 #userWrapper 读取到的品牌/账号名，供人群夹条件校验保持前后一致
_DETECTED_USER_BRAND: str = config.LOGIN_EXPECTED_USER_TEXT


def get_detected_user_brand() -> str:
    """
    获取当前登录态检测时从右上角 `#userWrapper` 读取到的账号/品牌名。

    :return: 品牌/账号名字符串
    """
    return _DETECTED_USER_BRAND or config.LOGIN_EXPECTED_USER_TEXT


def _resolve_chrome_executable() -> str:
    """
    查找本机可用的 Chrome 可执行文件路径。

    :return: 找到的 Chrome 绝对路径字符串
    :raises FileNotFoundError: 当所有候选路径均不存在时抛出
    """
    for candidate in config.CHROME_EXECUTABLE_CANDIDATES:
        if candidate and Path(candidate).is_file():
            return candidate
    raise FileNotFoundError(
        "未找到 Chrome 浏览器可执行文件，请检查安装路径："
        + ", ".join(config.CHROME_EXECUTABLE_CANDIDATES)
    )


def _is_cdp_port_ready(port: int, timeout_sec: float = 1.0) -> bool:
    """
    探测本地 CDP 远程调试端口是否已可连接（自动绕过系统代理）。

    :param port: Chrome 远程调试端口
    :param timeout_sec: 单次探测超时秒数
    :return: 端口已就绪返回 True，否则返回 False
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=timeout_sec) as resp:
            return resp.status == 200
    except Exception:
        return False


def launch_chrome(
    port: int = config.DEFAULT_CDP_PORT,
    profile_dir: str = config.DEFAULT_PROFILE_DIR,
) -> Optional[subprocess.Popen]:
    """
    使用独立用户数据目录启动开启远程调试端口（CDP）的 Chrome 浏览器，并等待端口就绪。
    若目标端口已有 Chrome 远程调试实例在运行，则直接复用，避免重复拉起。

    :param port: Chrome 远程调试端口号（默认读取 config.CDP_PORT）
    :param profile_dir: 独立的 Chrome 用户数据目录（默认使用项目内相对目录 .chrome_profile）
    :return: 新启动的 Chrome 子进程对象；若复用已有实例则返回 None
    """
    if _is_cdp_port_ready(port):
        logger.info("[浏览器] 检测到端口 %s 已有 Chrome 远程调试实例在运行，直接复用。", port)
        return None

    normalized_profile = os.path.normpath(os.path.abspath(profile_dir))
    if config.FORBIDDEN_DEFAULT_PROFILE_SUBSTR.lower() in normalized_profile.lower():
        raise ValueError(
            f"profile_dir 不能指向 Chrome 默认配置目录: {normalized_profile}，"
            f"请使用独立目录（如 {config.DEFAULT_PROFILE_DIR}）。"
        )

    Path(normalized_profile).mkdir(parents=True, exist_ok=True)
    chrome_exe = _resolve_chrome_executable()

    cmd = [
        chrome_exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={normalized_profile}",
        "--no-first-run",
        "--no-default-browser-check",
        config.YUNTU_SEARCH_OVERVIEW_URL,
    ]
    logger.info("[浏览器] 启动 Chrome 远程调试: port=%s, profile=%s", port, normalized_profile)
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    logger.info("[浏览器] Chrome 进程已拉起 (PID=%s)，等待远程调试端口 %s 就绪...", proc.pid, port)

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if _is_cdp_port_ready(port):
            logger.info("[浏览器] Chrome 远程调试端口 %s 已就绪。", port)
            return proc
        time.sleep(0.5)

    logger.warning("[浏览器] 等待端口 %s 就绪超时，后续连接阶段将继续尝试。", port)
    return proc


_NON_WEB_URL_PREFIXES: tuple[str, ...] = (
    "chrome://",
    "chrome-extension://",
    "devtools://",
    "edge://",
    "view-source:",
)


def _is_page_usable(page: Page) -> bool:
    """
    检查 Playwright Page 是否仍处于存活且可交互状态（排除已关闭或 Frame detached 的幽灵页）。

    :param page: Playwright Page 对象
    :return: 页面健康可用返回 True，否则返回 False
    """
    try:
        if page.is_closed():
            return False
        return page.evaluate("() => 1") == 1
    except Exception:
        return False


def _pick_best_page(browser: Browser) -> Page:
    """
    从已接管的 Chrome 浏览器所有标签页中，按优先级挑选一个健康可用的网页标签页。

    优先级：
    1) 已打开云图品牌搜索目标页的健康标签页；
    2) 已打开任意云图域名（yuntu.oceanengine.com）的健康标签页；
    3) 其他普通 http(s):// 或 about:blank 的健康标签页；
    4) 若所有现有标签页均不可用（如全为 detached / 扩展页），则新建一个空白标签页。

    :param browser: 已连接的 Playwright Browser 对象
    :return: 健康可用的 Playwright Page 对象
    """
    contexts = browser.contexts
    candidates: list[tuple[int, Page, str]] = []

    for ctx in contexts:
        for p in ctx.pages:
            url = (p.url or "").strip()
            if not url or url.startswith(_NON_WEB_URL_PREFIXES):
                continue
            if not _is_page_usable(p):
                logger.debug("[CDP] 跳过已 detached 或不可用的标签页: %s", url or "(空URL)")
                continue

            if config.YUNTU_SEARCH_OVERVIEW_PATH in url:
                priority = 0
            elif "yuntu.oceanengine.com" in url:
                priority = 1
            elif url.startswith(("http://", "https://")):
                priority = 2
            elif url == "about:blank":
                priority = 3
            else:
                priority = 4
            candidates.append((priority, p, url))

    if candidates:
        candidates.sort(key=lambda item: item[0])
        _, chosen, chosen_url = candidates[0]
        try:
            chosen.bring_to_front()
        except Exception:
            pass
        logger.info("[CDP] 已接管可用标签页（共 %d 个候选）: %s", len(candidates), chosen_url)
        return chosen

    context = contexts[0] if contexts else browser.new_context()
    page = context.new_page()
    logger.info("[CDP] 未找到可用现有标签页（原有页面可能为空/扩展页/已 detached），已新建空白标签页。")
    return page


def connect_browser(cdp_url: str = config.DEFAULT_CDP_URL) -> Page:
    """
    通过 CDP 协议接管已运行的 Chrome 浏览器，并返回当前可用标签页。

    连接前会自动设置 NO_PROXY=127.0.0.1,localhost，避免系统代理劫持本地调试端口导致 502。

    :param cdp_url: Chrome 远程调试地址，例如 "http://127.0.0.1:9993"
    :return: 已接管的 Playwright Page 对象
    """
    global _ACTIVE_PLAYWRIGHT, _ACTIVE_BROWSER

    # 防止系统代理把 127.0.0.1 / localhost 转发到代理服务器导致 502 Bad Gateway
    existing_no_proxy = os.environ.get("NO_PROXY", "")
    required_hosts = ["127.0.0.1", "localhost"]
    merged_hosts = [h.strip() for h in existing_no_proxy.split(",") if h.strip()]
    for host in required_hosts:
        if host not in merged_hosts:
            merged_hosts.append(host)
    no_proxy_value = ",".join(merged_hosts)
    os.environ["NO_PROXY"] = no_proxy_value
    os.environ["no_proxy"] = no_proxy_value
    logger.info("[CDP] 已设置 NO_PROXY=%s，正在连接 %s ...", no_proxy_value, cdp_url)

    if _ACTIVE_PLAYWRIGHT is None:
        _ACTIVE_PLAYWRIGHT = sync_playwright().start()

    try:
        browser = _ACTIVE_PLAYWRIGHT.chromium.connect_over_cdp(cdp_url)
    except Exception as exc:
        logger.error(
            "[CDP] 连接 %s 失败: %s。请确认 Chrome 已使用 --remote-debugging-port 启动，"
            "且未指向默认 User Data 目录。",
            cdp_url,
            exc,
        )
        raise

    _ACTIVE_BROWSER = browser
    return _pick_best_page(browser)


def disconnect_browser() -> None:
    """
    释放 Playwright 客户端连接句柄（不关闭用户手动打开的 Chrome 窗口）。

    :return: None
    """
    global _ACTIVE_PLAYWRIGHT, _ACTIVE_BROWSER
    if _ACTIVE_PLAYWRIGHT is not None:
        try:
            _ACTIVE_PLAYWRIGHT.stop()
        except Exception as exc:
            logger.debug("[CDP] 释放 Playwright 连接时忽略异常: %s", exc)
        finally:
            _ACTIVE_PLAYWRIGHT = None
            _ACTIVE_BROWSER = None
            logger.info("[CDP] 已断开脚本连接，Chrome 窗口保持打开状态。")


def _ensure_usable_page(page: Page) -> Page:
    """
    确保当前 Page 句柄仍健康可用；若已关闭或 Frame detached，则从当前 Browser 重新挑选最佳可用标签页。

    :param page: 当前 Playwright Page 对象
    :return: 可用的 Playwright Page 对象
    """
    if _is_page_usable(page):
        return page
    if _ACTIVE_BROWSER is not None:
        logger.warning("[CDP] 当前标签页已失效或 Frame detached，正在重新接管可用标签页...")
        return _pick_best_page(_ACTIVE_BROWSER)
    return page


def _navigate_to_search_brand_page(page: Page) -> Page:
    """
    若当前页面未处于云图品牌搜索页面，则直接跳转至配置的目标搜索概览页 URL。
    若跳转过程中遇到 Frame detached，则自动重新挑选/新建可用标签页并重试一次。

    :param page: Playwright Page 对象
    :return: 跳转后可用的 Playwright Page 对象
    """
    page = _ensure_usable_page(page)
    current_url = (page.url or "").strip()
    if config.YUNTU_SEARCH_OVERVIEW_PATH in current_url:
        return page

    logger.info("[登录] 当前页面非目标搜索概览页，正在跳转至: %s", config.YUNTU_SEARCH_OVERVIEW_URL)
    try:
        page.goto(config.YUNTU_SEARCH_OVERVIEW_URL, wait_until="domcontentloaded", timeout=30_000)
        return page
    except Exception as exc:
        logger.warning("[登录] 跳转目标页时捕获异常: %s", exc)
        if _ACTIVE_BROWSER is not None and (not _is_page_usable(page) or "detached" in str(exc).lower()):
            logger.info("[登录] 检测到标签页已 detached，新建/切换可用标签页后重试跳转...")
            page = _pick_best_page(_ACTIVE_BROWSER)
            if config.YUNTU_SEARCH_OVERVIEW_PATH not in (page.url or ""):
                try:
                    page.goto(config.YUNTU_SEARCH_OVERVIEW_URL, wait_until="domcontentloaded", timeout=30_000)
                except Exception as retry_exc:
                    logger.warning("[登录] 重试跳转目标页时再次捕获异常（继续检测页面状态）: %s", retry_exc)
        return page


def _is_logged_in(page: Page, timeout_ms: int = config.TIMEOUT_LOGIN_CHECK_MS) -> bool:
    """
    检测页面右上角是否出现登录成功后的唯一用户信息元素 `#userWrapper`，并缓存读取到的品牌名供后续人群夹条件校验绑定使用。
    绝不读取任何账号密码输入框内容。

    :param page: Playwright Page 对象
    :param timeout_ms: 等待 `#userWrapper` 可见的超时时间（毫秒）
    :return: 检测到已登录且匹配右上角用户信息元素返回 True，否则返回 False
    """
    global _DETECTED_USER_BRAND
    expected_user = config.LOGIN_EXPECTED_USER_TEXT.strip()
    user_wrapper = page.locator(config.LOGIN_USER_WRAPPER_SELECTOR).first
    try:
        user_wrapper.wait_for(state="visible", timeout=timeout_ms)
        raw_text = (user_wrapper.inner_text(timeout=2000) or "").strip()
        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        brand_name = lines[0] if lines else raw_text
        actual_text = " ".join(lines)

        if expected_user:
            if expected_user in actual_text:
                _DETECTED_USER_BRAND = brand_name if expected_user in brand_name else expected_user
                logger.info(
                    "[登录检测] 命中右上角用户信息元素 %s（绑定品牌名=『%s』，完整文本: %s）",
                    config.LOGIN_USER_WRAPPER_SELECTOR,
                    _DETECTED_USER_BRAND,
                    actual_text,
                )
                return True
            logger.warning(
                "[登录检测] 检测到 %s 但内容为『%s』，未包含预期账号/品牌『%s』。",
                config.LOGIN_USER_WRAPPER_SELECTOR,
                actual_text,
                expected_user,
            )
            return False

        if brand_name:
            _DETECTED_USER_BRAND = brand_name
            logger.info("[登录检测] 命中右上角用户信息元素 %s（绑定品牌名=『%s』）", config.LOGIN_USER_WRAPPER_SELECTOR, _DETECTED_USER_BRAND)
            return True
    except Exception:
        return False
    return False


def wait_for_user_login(page: Page) -> Page:
    """
    自动跳转至云图品牌搜索目标页，并检测右上角 `#userWrapper` 确认登录状态。

    若当前尚未登录：
    - 无需用户在控制台按任意键确认；
    - 绝不在等待期间反复刷新或重定向页面（避免打断用户输入账号/密码/验证码）；
    - 按 `config.LOGIN_POLL_INTERVAL_SEC`（默认 8 秒）温和轮询检测，一旦检测到右上角 `#userWrapper`
      出现即自动继续后续圈包流程。

    :param page: Playwright Page 对象
    :return: 登录态验证通过后的可用 Playwright Page 对象
    :raises TimeoutError: 超过 `config.LOGIN_POLL_TIMEOUT_SEC` 仍未检测到登录成功时抛出
    """
    page = _ensure_usable_page(page)
    logger.info("[登录] 开始检查云图平台登录状态（当前 URL: %s）...", page.url)

    # 首次进入时，如果当前页面还不在云图域名下，主动跳转目标页（让页面自动引导到登录页或业务页）
    if "yuntu.oceanengine.com" not in (page.url or ""):
        page = _navigate_to_search_brand_page(page)
    elif config.YUNTU_SEARCH_OVERVIEW_PATH not in (page.url or "") and "login" not in (page.url or "").lower():
        page = _navigate_to_search_brand_page(page)

    if _is_logged_in(page):
        logger.info("[登录] 检测到已处于登录状态，直接继续执行。")
        return page

    poll_interval = max(5.0, float(config.LOGIN_POLL_INTERVAL_SEC))
    max_wait = max(60.0, float(config.LOGIN_POLL_TIMEOUT_SEC))
    start_ts = time.monotonic()

    logger.info(
        "[登录] 当前尚未检测到已登录状态，请在打开的 Chrome 窗口中完成登录（确认右上角显示『%s』）。"
        "脚本将每 %.0f 秒自动检测一次，无需手动按键，登录完成后自动继续...",
        config.LOGIN_EXPECTED_USER_TEXT,
        poll_interval,
    )

    while True:
        elapsed = time.monotonic() - start_ts
        if elapsed >= max_wait:
            raise TimeoutError(
                f"等待用户登录超时（>{max_wait:.0f}s），仍未检测到右上角元素 "
                f"{config.LOGIN_USER_WRAPPER_SELECTOR}（预期包含『{config.LOGIN_EXPECTED_USER_TEXT}』）。"
            )

        time.sleep(poll_interval)

        # 不抢焦点、不刷新，仅静默检查浏览器中所有健康云图标签页是否已出现 #userWrapper
        if _ACTIVE_BROWSER is not None:
            for ctx in _ACTIVE_BROWSER.contexts:
                for candidate_page in ctx.pages:
                    cand_url = (candidate_page.url or "").strip()
                    if "yuntu.oceanengine.com" not in cand_url:
                        continue
                    if not _is_page_usable(candidate_page):
                        continue
                    if _is_logged_in(candidate_page, timeout_ms=1500):
                        logger.info("[登录] 自动检测到用户已完成登录（URL: %s），准备继续执行圈包流程。", cand_url)
                        return candidate_page
        else:
            if _is_page_usable(page) and _is_logged_in(page, timeout_ms=1500):
                logger.info("[登录] 自动检测到用户已完成登录（URL: %s），准备继续执行圈包流程。", page.url)
                return page

        logger.info(
            "[登录] 仍在等待登录完成（每 %.0f 秒检测一次，已等待 %.0fs，请直接在 Chrome 中操作）...",
            poll_interval,
            time.monotonic() - start_ts,
        )
