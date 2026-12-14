"""
云图平台人群包取数自动化 - 主程序入口。

职责：
1. 初始化控制台 + 文件双通道日志（yuntu_automation.log）
2. 接管已开启远程调试端口的 Chrome 浏览器（不无头、不脚本内登录）
3. 等待用户手动登录就绪
4. 读取 人群包配置.xlsx，逐行执行完整人群包取数流程
5. 单行失败不中断批处理，最终输出成功/失败汇总统计
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import config
from browser import connect_browser, disconnect_browser, launch_chrome, wait_for_user_login
from excel_io import create_template_xlsx, read_config_xlsx
from path_graph import click_floating_element, click_path_module
from yuntu_flow import (
    add_to_operation_pool,
    create_crowd,
    goto_crowd_list,
    goto_search_overview,
    process_one_row,
    select_time_range,
)

# 统一导出全部 12 个规格函数，便于外部测试或二次编排直接引用
__all__ = [
    "launch_chrome",
    "connect_browser",
    "wait_for_user_login",
    "read_config_xlsx",
    "goto_search_overview",
    "select_time_range",
    "click_path_module",
    "click_floating_element",
    "goto_crowd_list",
    "add_to_operation_pool",
    "create_crowd",
    "process_one_row",
]


def setup_logging(
    latest_log_file: str = config.LATEST_LOG_FILE_PATH,
) -> logging.Logger:
    """
    初始化全局日志系统，同时输出到控制台和最新一次运行日志（latest_run.log，每次运行覆盖写入）。

    :param latest_log_file: 最新一次运行日志路径
    :return: 配置完成的根 Logger 对象
    """
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    # 避免重复注册 handler
    if root_logger.handlers:
        root_logger.handlers.clear()

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    root_logger.addHandler(console_handler)

    if latest_log_file:
        latest_file_handler = logging.FileHandler(latest_log_file, mode="w", encoding="utf-8")
        latest_file_handler.setLevel(logging.INFO)
        latest_file_handler.setFormatter(formatter)
        root_logger.addHandler(latest_file_handler)

    return root_logger


def parse_args() -> argparse.Namespace:
    """
    解析命令行参数，支持自定义配置表路径、CDP 端口及可选自动启动 Chrome。

    :return: 解析后的 argparse.Namespace 参数对象
    """
    parser = argparse.ArgumentParser(description="云图平台人群包自动化取数工具（CDP 接管模式）")
    parser.add_argument(
        "--config",
        default=config.CONFIG_XLSX_PATH,
        help=f"人群包配置 xlsx 文件路径（默认: {config.CONFIG_XLSX_PATH}）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=config.DEFAULT_CDP_PORT,
        help=f"Chrome 远程调试端口（默认: {config.DEFAULT_CDP_PORT}）",
    )
    parser.add_argument(
        "--profile-dir",
        default=config.DEFAULT_PROFILE_DIR,
        help=f"独立 Chrome Profile 目录（默认: {config.DEFAULT_PROFILE_DIR}）",
    )
    parser.add_argument(
        "--launch-chrome",
        action="store_true",
        help="若尚未通过 run.bat 启动 Chrome，可加上此参数由脚本拉起 Chrome",
    )
    parser.add_argument(
        "--init-template",
        action="store_true",
        help="仅生成标准『人群包配置.xlsx』模板后退出",
    )
    return parser.parse_args()


def main() -> int:
    """
    自动化主入口函数，串联浏览器接管、登录检测、配置读取与逐行执行流程。

    :return: 进程退出码（全部成功返回 0，存在失败或异常返回 1）
    """
    args = parse_args()
    logger = setup_logging()

    if args.init_template:
        created_path = create_template_xlsx(args.config)
        logger.info("已生成配置模板: %s", created_path)
        return 0

    if not (config.YUNTU_ADVERTISER_ID.isascii() and config.YUNTU_ADVERTISER_ID.isdecimal()):
        logger.error("请从 config.example.yaml 创建本地 config.yaml，并将 yuntu_advertiser_id 设置为云图网址中的 aadvid（仅数字）。")
        return 1

    if not Path(args.config).is_file():
        logger.error("未找到配置文件: %s。可运行 `python main.py --init-template` 生成模板。", args.config)
        return 1

    try:
        rows = read_config_xlsx(args.config)
    except Exception as exc:
        logger.exception("读取配置文件失败: %s", exc)
        return 1

    if not rows:
        logger.warning("配置文件中没有可执行的人群包行，程序结束。")
        return 0

    if args.launch_chrome:
        try:
            launch_chrome(port=args.port, profile_dir=args.profile_dir)
        except Exception as exc:
            logger.exception("启动 Chrome 失败: %s", exc)
            return 1

    cdp_url = f"http://127.0.0.1:{args.port}"
    success_list: list[str] = []
    failed_items: list[tuple[str, str]] = []

    try:
        page = connect_browser(cdp_url)
        page = wait_for_user_login(page)

        for idx, row in enumerate(rows, start=1):
            crowd_name = row["人群名字"]
            logger.info("[进度] 正在执行 (%d/%d): %s", idx, len(rows), crowd_name)
            ok = process_one_row(page, row)
            if ok:
                success_list.append(crowd_name)
            else:
                reason = str(row.get("_fail_reason") or "未知原因").strip()
                failed_items.append((crowd_name, reason))
    except KeyboardInterrupt:
        logger.warning("收到用户中断信号，停止后续任务。")
        return 130
    except Exception as exc:
        logger.exception("主流程执行异常: %s", exc)
        return 1
    finally:
        disconnect_browser()

    logger.info("==================== 执行汇总 ====================")
    logger.info("总计任务数: %d | 成功: %d | 失败/跳过: %d", len(rows), len(success_list), len(failed_items))
    if success_list:
        logger.info("成功人群包列表: %s", ", ".join(success_list))
    if failed_items:
        logger.warning("---------- 以下人群包圈包失败（原因明细） ----------")
        for failed_name, fail_reason in failed_items:
            logger.warning("  - 人群包『%s』圈包失败，原因: %s", failed_name, fail_reason)
        logger.warning("----------------------------------------------------")
    logger.info("最新一次运行日志: %s", config.LATEST_LOG_FILE_PATH)
    logger.info("==================================================")

    # 全部行正常遍历完成即正常结束（退出码 0），圈不到的人群已在上方统一汇总输出
    return 0


if __name__ == "__main__":
    sys.exit(main())
