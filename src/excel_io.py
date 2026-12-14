"""
云图平台人群包自动化 - Excel 配置表读写与模板生成模块。

支持：
- 使用 openpyxl(data_only=True) 读取 人群包配置.xlsx
- 当 共计X天 留空且 开始时间/结束时间 存在时，自动计算 (结束时间 - 开始时间 + 1) 并安全回写
  （回写时采用 data_only=False 重新打开，避免覆盖其他行的 Excel 公式）
- 生成带数据验证下拉菜单与样式的标准模板文件
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

import config

logger = logging.getLogger(__name__)


def _parse_date_value(raw_val: Any) -> Optional[date]:
    """
    将 Excel 单元格值（datetime / date / 字符串）规范化为 date 对象。

    :param raw_val: 单元格原始值
    :return: 解析成功返回 datetime.date，空值返回 None
    :raises ValueError: 当非空值无法按 YYYY-MM-DD 解析时抛出
    """
    if raw_val is None:
        return None
    if isinstance(raw_val, datetime):
        return raw_val.date()
    if isinstance(raw_val, date):
        return raw_val
    text = str(raw_val).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"日期格式错误: '{text}'，请使用 YYYY-MM-DD 格式。")


def _normalize_cell_str(raw_val: Any) -> str:
    """
    将单元格值规范化为去除首尾空格的字符串，空值返回空串。

    :param raw_val: 单元格原始值
    :return: 清洗后的字符串
    """
    if raw_val is None:
        return ""
    return str(raw_val).strip()


def parse_multi_values(raw_text: str) -> list[str]:
    """
    将单元格中的多值配置（支持 , / ， / 、 / ; / ； / | / / / 换行 分隔）解析为去重保序列表。
    注意：不按 '+' 拆分，因为单个搜索词包名本身可能包含 '+'（如“示例词包+A”）。

    :param raw_text: 原始单元格字符串
    :return: 清洗、去重且保持原顺序的字符串列表
    """
    text = (raw_text or "").strip()
    if not text:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for part in re.split(config.MULTI_VALUE_SEPARATORS_REGEX, text):
        item = part.strip()
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def parse_path_graph_values(raw_text: str) -> list[str]:
    """
    解析『搜索路径图』多值配置。留空或包含『全部路径』时展开为全部默认路径模块。

    :param raw_text: 『搜索路径图』单元格原始字符串
    :return: 目标路径模块名称列表（去重保序）
    """
    items = parse_multi_values(raw_text)
    if not items or "全部路径" in items:
        return list(config.DEFAULT_ALL_PATH_MODULES)
    return items


def read_config_xlsx(path: str = config.CONFIG_XLSX_PATH) -> list[dict]:
    """
    读取人群包配置 xlsx 文件为字典列表，并在需要时自动计算并回写“共计X天”。

    使用 data_only=True 读取公式计算结果；若某行“共计X天”为空且开始/结束时间存在，
    自动计算 (结束时间 - 开始时间 + 1) 并回写到原文件对应单元格。

    :param path: xlsx 配置文件路径
    :return: 配置行字典列表，每项对应一个独立人群包任务
    """
    xlsx_path = Path(path)
    if not xlsx_path.is_file():
        raise FileNotFoundError(f"未找到配置文件: {xlsx_path}")

    wb_read = openpyxl.load_workbook(xlsx_path, data_only=True)
    ws_read = wb_read.active

    # 解析表头并校验必填列
    header_row = [
        _normalize_cell_str(cell.value)
        for cell in next(ws_read.iter_rows(min_row=1, max_row=1))
    ]
    col_index_map: dict[str, int] = {
        name: idx for idx, name in enumerate(header_row) if name
    }

    missing_cols = [col for col in config.EXCEL_COLUMNS if col not in col_index_map]
    if missing_cols:
        wb_read.close()
        raise ValueError(f"配置文件缺少必要列: {', '.join(missing_cols)}")

    rows: list[dict] = []
    days_writeback: dict[int, int] = {}

    for excel_row_num in range(2, ws_read.max_row + 1):
        raw_values = [
            ws_read.cell(row=excel_row_num, column=col_index_map[col] + 1).value
            for col in config.EXCEL_COLUMNS
        ]
        # 跳过整行全空的记录
        if all(val is None or str(val).strip() == "" for val in raw_values):
            continue

        row_dict: dict[str, Any] = {
            col: raw_values[i] for i, col in enumerate(config.EXCEL_COLUMNS)
        }

        crowd_name = _normalize_cell_str(row_dict["人群名字"])
        time_window = _normalize_cell_str(row_dict["时间窗"])
        if not crowd_name:
            logger.warning("[配置] 第 %d 行缺少必填字段『人群名字』，已跳过。", excel_row_num)
            continue
        if not time_window:
            logger.warning("[配置] 第 %d 行（%s）缺少必填字段『时间窗』，已跳过。", excel_row_num, crowd_name)
            continue

        start_date = _parse_date_value(row_dict["开始时间"])
        end_date = _parse_date_value(row_dict["结束时间"])

        if time_window == "自定义" and (start_date is None or end_date is None):
            raise ValueError(
                f"第 {excel_row_num} 行（{crowd_name}）时间窗为『自定义』，"
                "但『开始时间』或『结束时间』为空。"
            )

        if start_date and end_date and end_date < start_date:
            raise ValueError(
                f"第 {excel_row_num} 行（{crowd_name}）结束时间 ({end_date}) "
                f"早于开始时间 ({start_date})。"
            )

        total_days_raw = row_dict["共计X天"]
        total_days: Optional[int] = None
        if total_days_raw is not None and str(total_days_raw).strip() != "":
            try:
                total_days = int(float(total_days_raw))
            except (TypeError, ValueError):
                total_days = None

        if total_days is None and start_date and end_date:
            total_days = (end_date - start_date).days + 1
            days_writeback[excel_row_num] = total_days
            logger.info(
                "[配置] 第 %d 行（%s）『共计X天』为空，已自动计算为 %d 天并准备回写。",
                excel_row_num,
                crowd_name,
                total_days,
            )

        operation_pool = _normalize_cell_str(row_dict["运算池"]) or config.DEFAULT_OPERATION_POOL
        if operation_pool not in config.OPERATION_POOL_OPTIONS:
            logger.warning(
                "[配置] 第 %d 行（%s）运算池值『%s』不在建议范围内，回退为默认『%s』。",
                excel_row_num,
                crowd_name,
                operation_pool,
                config.DEFAULT_OPERATION_POOL,
            )
            operation_pool = config.DEFAULT_OPERATION_POOL

        keyword_raw = _normalize_cell_str(row_dict["搜索词包"])
        path_graph_raw = _normalize_cell_str(row_dict["搜索路径图"])
        # 搜索词包为单选，不可多选；若单元格误填多个分隔值则告警并仅取第 1 个
        keyword_parts = parse_multi_values(keyword_raw)
        if len(keyword_parts) > 1:
            logger.warning(
                "[配置] 第 %d 行（%s）『搜索词包』仅支持单选不可多选（原值: %r），已自动仅取首个『%s』。",
                excel_row_num,
                crowd_name,
                keyword_raw,
                keyword_parts[0],
            )
        keyword_single = keyword_parts[0] if keyword_parts else ""
        keyword_list = [keyword_single] if keyword_single else []
        path_graph_list = parse_path_graph_values(path_graph_raw)

        # 可选读取“类目”或“行业类目”列（表格不含该列时留空，保持页面当前类目或配置默认类目）
        category_raw = ""
        for cat_col in ("类目", "行业类目"):
            if cat_col in col_index_map:
                category_raw = _normalize_cell_str(
                    ws_read.cell(row=excel_row_num, column=col_index_map[cat_col] + 1).value
                )
                break

        parsed_row = {
            "_row_index": excel_row_num,
            "人群名字": crowd_name,
            "类目": category_raw,
            "时间窗": time_window,
            "开始时间": start_date.strftime("%Y-%m-%d") if start_date else "",
            "结束时间": end_date.strftime("%Y-%m-%d") if end_date else "",
            "共计X天": total_days,
            "搜索词包": keyword_single,
            "搜索词包列表": keyword_list,
            "搜索路径图": path_graph_raw,
            "搜索路径图列表": path_graph_list,
            "运算池": operation_pool,
        }
        rows.append(parsed_row)

    wb_read.close()

    # 若存在需要回写的“共计X天”，使用 data_only=False 重新打开仅回写真正留空的单元格，绝不覆盖原公式
    if days_writeback:
        wb_write = openpyxl.load_workbook(xlsx_path, data_only=False)
        ws_write = wb_write.active
        days_col_num = col_index_map["共计X天"] + 1
        written_count = 0
        for excel_row_num, computed_days in days_writeback.items():
            raw_cell_val = ws_write.cell(row=excel_row_num, column=days_col_num).value
            if isinstance(raw_cell_val, str) and raw_cell_val.strip().startswith("="):
                logger.info(
                    "[配置] 第 %d 行『共计X天』已存在公式 (%s)，保留公式不覆盖，运行时使用计算值 %d。",
                    excel_row_num,
                    raw_cell_val,
                    computed_days,
                )
                continue
            ws_write.cell(row=excel_row_num, column=days_col_num, value=computed_days)
            written_count += 1
        if written_count > 0:
            wb_write.save(xlsx_path)
            logger.info("[配置] 已回写 %d 行的『共计X天』到 %s。", written_count, xlsx_path.name)
        wb_write.close()

    logger.info("[配置] 共读取到 %d 条有效人群包配置。", len(rows))
    return rows


def create_template_xlsx(path: str = config.CONFIG_XLSX_PATH) -> Path:
    """
    生成标准格式的『人群包配置.xlsx』模板，含表头样式、下拉校验和示例数据。

    :param path: 生成的目标 xlsx 文件路径
    :return: 已生成的 Path 对象
    """
    target_path = Path(path)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "人群包配置"

    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(name="Microsoft YaHei", size=11, bold=True, color="FFFFFF")
    body_font = Font(name="Microsoft YaHei", size=10)
    center_align = Alignment(horizontal="center", vertical="center")

    # 写入表头
    for col_idx, col_name in enumerate(config.EXCEL_COLUMNS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=col_name)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = center_align

    # 示例行（覆盖多搜索词包、多搜索路径图、自定义公式及留空自动回写等场景；多值用逗号/顿号分隔，保留词包内的 +）
    sample_rows = [
        ["示例人群_近7天全路径", "近7天", "", "", "", "示例词包+A", "全部路径", "并集"],
        ["示例人群_近30天多路径", "近30天", "", "", "", "示例词包+B", "直接搜索,达人内容", "并集"],
        ["示例人群_自定义30天全路径", "自定义", "2026-11-01", "2026-11-30", '=IF(AND(C4<>"",D4<>""),DATEVALUE(D4)-DATEVALUE(C4)+1,"")', "示例词包+A", "全部路径", "并集"],
        ["不限词包_自定义自动回写天数", "自定义", "2026-12-01", "2026-12-07", "", "", "", "交集"],
    ]

    for row_idx, sample in enumerate(sample_rows, start=2):
        for col_idx, value in enumerate(sample, start=1):
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.font = body_font
            cell.alignment = center_align

    # 下拉数据验证（应用于第 2~200 行）
    dv_time = DataValidation(type="list", formula1='"近7天,近30天,自定义"', allow_blank=False)
    # 搜索路径图支持多选输入（如 直接搜索、达人内容），使用 information 级别保留下拉提示但不拦截多值输入
    dv_path = DataValidation(
        type="list",
        formula1='"直接搜索,达人内容,直接搜索、达人内容,全部路径"',
        allow_blank=True,
        errorStyle="information",
    )
    dv_path.promptTitle = "支持多路径选择"
    dv_path.prompt = "可单选下拉项，或用 逗号(,) / 顿号(、) / 分号(;) 组合多个路径，例如：直接搜索、达人内容；留空或填『全部路径』表示全选。"
    dv_pool = DataValidation(type="list", formula1='"并集,交集"', allow_blank=False)

    ws.add_data_validation(dv_time)
    ws.add_data_validation(dv_path)
    ws.add_data_validation(dv_pool)

    dv_time.add("B2:B200")
    dv_path.add("G2:G200")
    dv_pool.add("H2:H200")

    # 列宽自适应
    col_widths = {
        "A": 28,
        "B": 12,
        "C": 14,
        "D": 14,
        "E": 12,
        "F": 22,
        "G": 20,
        "H": 12,
    }
    for col_letter, width in col_widths.items():
        ws.column_dimensions[col_letter].width = width
    ws.row_dimensions[1].height = 24
    ws.freeze_panes = "A2"

    wb.save(target_path)
    wb.close()
    logger.info("[配置] 已生成标准配置模板: %s", target_path)
    return target_path
