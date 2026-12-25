"""
金蝶云星空 MCP Server
支持模块：供应链（采购/销售）、库存（出入库/即时库存）、基础资料（物料/客户/供应商）
认证方式：私有云 WebAPI + ValidateUser（账号密码）登录拿 SessionId，后续请求带 Cookie。仅支持账号密码登录，不使用第三方应用授权。
SQL Server 探查：系统目录只读查询，辅助理解数据库结构（可选功能）
Harness 层：操作链约束（harness/）、反馈循环、结构化退出条件、失败追溯
"""

import asyncio
import base64
import binascii
import hashlib
import json
import math
import os
import re
import time
from datetime import datetime
from urllib.parse import urlparse
from typing import Any, List, Literal, Optional, Callable
from collections import defaultdict
from dataclasses import dataclass, field

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.prompts.base import UserMessage
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# ─────────────────────────────────────────────
# 使用日志模块（改进反馈层）
# 记录每次工具调用的参数、耗时、结果，用于分析改进 MCP
# ─────────────────────────────────────────────
_USAGE_LOG_FILE = os.environ.get("MCP_USAGE_LOG", "usage_log.jsonl")
_ERROR_STATS: dict[str, int] = defaultdict(int)  # 错误类型统计
_TOOL_STATS: dict[str, dict] = defaultdict(lambda: {
    "total": 0, "success": 0, "failed": 0, "total_ms": 0
})

def _get_log_dir() -> str:
    """获取日志目录，优先使用环境变量指定的目录"""
    log_dir = os.environ.get("MCP_USAGE_LOG_DIR", ".")
    os.makedirs(log_dir, exist_ok=True)
    return log_dir

def _sanitize_params(params: dict, max_len: int = 200) -> dict:
    """清理参数，移除敏感信息和过长的值"""
    sensitive_keys = {"password", "secret", "app_sec", "token", "cookie", "session"}
    sanitized = {}
    for k, v in params.items():
        k_lower = k.lower()
        if k_lower in sensitive_keys:
            sanitized[k] = "***"
        elif isinstance(v, str) and len(v) > max_len:
            sanitized[k] = v[:max_len] + "..."
        elif isinstance(v, dict):
            sanitized[k] = _sanitize_params(v, max_len)
        elif isinstance(v, list) and len(v) > 10:
            sanitized[k] = v[:10] + [f"...({len(v)-10} more)"]
        else:
            sanitized[k] = v
    return sanitized

def log_tool_usage(tool_name: str, params: dict, duration_ms: float,
                   success: bool, result_preview: str = "", error_type: str = ""):
    """记录单次工具调用"""
    log_entry = {
        "timestamp": datetime.now().isoformat(),
        "tool": tool_name,
        "params_keys": list(params.keys()),
        "duration_ms": round(duration_ms, 2),
        "success": success,
        "error_type": error_type,
        "result_preview": result_preview[:500] if result_preview else "",
    }
    log_path = os.path.join(_get_log_dir(), _USAGE_LOG_FILE)
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
    except Exception:
        pass  # 日志记录失败不影响主流程

    # 统计聚合
    _TOOL_STATS[tool_name]["total"] += 1
    _TOOL_STATS[tool_name]["total_ms"] += duration_ms
    if success:
        _TOOL_STATS[tool_name]["success"] += 1
    else:
        _TOOL_STATS[tool_name]["failed"] += 1
        if error_type:
            _ERROR_STATS[error_type] += 1

def get_usage_stats() -> dict:
    """获取使用统计摘要"""
    return {
        "tool_stats": dict(_TOOL_STATS),
        "error_stats": dict(_ERROR_STATS),
        "log_file": os.path.join(_get_log_dir(), _USAGE_LOG_FILE),
    }

def with_usage_log(tool_name: str):
    """工具函数日志装饰器：自动记录调用参数、耗时、结果"""
    def decorator(func: Callable) -> Callable:
        async def wrapper(*args, **kwargs):
            start = time.perf_counter()
            # 从 kwargs 中提取参数（用于日志）
            params = {}
            for k, v in kwargs.items():
                if k not in ("return_response",):
                    params[k] = v
            # 如果有 self 参数（类方法），尝试提取其 attributes
            if args and hasattr(args[0], "__dict__"):
                instance_attrs = {
                    k: v for k, v in vars(args[0]).items()
                    if not k.startswith("_") and k not in ("mcp", "client", "logger")
                }
                params["_context"] = _sanitize_params(instance_attrs, max_len=100)
            sanitized_params = _sanitize_params(params)

            success = False
            result_preview = ""
            error_type = ""
            try:
                result = await func(*args, **kwargs)
                success = True
                if isinstance(result, str):
                    result_preview = result[:200]
                return result
            except Exception as e:
                error_type = type(e).__name__
                result_preview = str(e)[:200]
                raise
            finally:
                duration_ms = (time.perf_counter() - start) * 1000
                log_tool_usage(
                    tool_name=tool_name,
                    params=sanitized_params,
                    duration_ms=duration_ms,
                    success=success,
                    result_preview=result_preview,
                    error_type=error_type,
                )
        return wrapper
    return decorator


class ToolLogger:
    """工具函数日志上下文管理器，使用方法:

    ```python
    async def kingdee_query_bills(params) -> str:
        with ToolLogger("kingdee_query_bills", params) as logger:
            # ... 执行逻辑 ...
            logger.success(result)
            return result
    ```
    """
    def __init__(self, tool_name: str, params: dict):
        self.tool_name = tool_name
        self.params = _sanitize_params(params)
        self.start_time = time.perf_counter()
        self.success = False
        self.result_preview = ""
        self.error_type = ""

    def success(self, result: Any = None):
        self.success = True
        if result and isinstance(result, str):
            self.result_preview = result[:200]

    def error(self, exc: Exception):
        self.error_type = type(exc).__name__
        self.result_preview = str(exc)[:200]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        duration_ms = (time.perf_counter() - self.start_time) * 1000
        if exc_val:
            self.error(exc_val)
        log_tool_usage(
            tool_name=self.tool_name,
            params=self.params,
            duration_ms=duration_ms,
            success=self.success,
            result_preview=self.result_preview,
            error_type=self.error_type,
        )
        return False  # 不阻止异常传播

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.__exit__(exc_type, exc_val, exc_tb)
        return False


def generate_usage_report(log_file: str = None) -> str:
    """生成使用报告"""
    import statistics

    if log_file is None:
        log_file = os.path.join(_get_log_dir(), _USAGE_LOG_FILE)

    if not os.path.exists(log_file):
        return "日志文件不存在，请先使用 MCP 工具。"

    # 读取所有日志
    entries = []
    try:
        with open(log_file, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    entries.append(json.loads(line.strip()))
                except json.JSONDecodeError:
                    continue
    except Exception as e:
        return f"读取日志失败: {e}"

    if not entries:
        return "日志为空。"

    # 统计分析
    total_calls = len(entries)
    successful = sum(1 for e in entries if e.get("success"))
    failed = total_calls - successful

    # 工具使用排行
    tool_counts = defaultdict(int)
    tool_durations = defaultdict(list)
    error_types = defaultdict(int)
    for e in entries:
        tool_counts[e.get("tool", "unknown")] += 1
        tool_durations[e.get("tool", "unknown")].append(e.get("duration_ms", 0))
        if not e.get("success"):
            err_type = e.get("error_type", "unknown")
            error_types[err_type] += 1

    # 耗时统计
    all_durations = [e.get("duration_ms", 0) for e in entries]
    avg_duration = statistics.mean(all_durations) if all_durations else 0
    median_duration = statistics.median(all_durations) if all_durations else 0

    # 构建报告
    report_lines = [
        "=" * 60,
        "MCP 使用报告",
        "=" * 60,
        f"生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"日志文件: {log_file}",
        f"记录条目: {total_calls}",
        f"成功/失败: {successful}/{failed} ({successful/total_calls*100:.1f}% 成功率)" if total_calls else "N/A",
        "",
        "-" * 60,
        "📊 工具使用排行 (Top 10)",
        "-" * 60,
    ]

    sorted_tools = sorted(tool_counts.items(), key=lambda x: x[1], reverse=True)[:10]
    for i, (tool, count) in enumerate(sorted_tools, 1):
        durations = tool_durations[tool]
        avg_t = statistics.mean(durations) if durations else 0
        success_rate = sum(1 for e in entries if e.get("tool") == tool and e.get("success")) / count * 100
        report_lines.append(
            f"  {i:2}. {tool:<40} {count:4} 次 (平均 {avg_t:.0f}ms, 成功率 {success_rate:.0f}%)"
        )

    if error_types:
        report_lines.extend([
            "",
            "-" * 60,
            "❌ 错误类型统计",
            "-" * 60,
        ])
        sorted_errors = sorted(error_types.items(), key=lambda x: x[1], reverse=True)
        for err_type, count in sorted_errors:
            report_lines.append(f"  • {err_type}: {count} 次")

    # 时段分布
    if entries:
        hours = defaultdict(int)
        for e in entries:
            try:
                hour = datetime.fromisoformat(e.get("timestamp", "")).hour
                hours[hour] += 1
            except (ValueError, TypeError):
                pass

        if hours:
            report_lines.extend([
                "",
                "-" * 60,
                "⏰ 使用时段分布",
                "-" * 60,
            ])
            max_count = max(hours.values())
            for h in range(24):
                count = hours.get(h, 0)
                bar = "█" * int(count / max_count * 20) if max_count > 0 else ""
                report_lines.append(f"  {h:02d}:00 {bar} {count}")

    # 性能建议
    slow_tools = [(t, d) for t, ds in tool_durations.items()
                  for d in ds if d > 5000]
    if slow_tools:
        report_lines.extend([
            "",
            "-" * 60,
            "⚡ 性能建议",
            "-" * 60,
        ])
        tool_slow = defaultdict(list)
        for t, d in slow_tools:
            tool_slow[t].append(d)
        for tool, durations in sorted(tool_slow.items(), key=lambda x: -statistics.mean(x[1]))[:5]:
            report_lines.append(f"  • {tool}: 平均 {statistics.mean(durations):.0f}ms (建议优化)")

    report_lines.extend([
        "",
        "=" * 60,
        f"📝 如需详细分析，请查看日志文件: {log_file}",
        "=" * 60,
    ])

    return "\n".join(report_lines)

# ─────────────────────────────────────────────
# 已知错误模式库（记忆层）
# 每次遇到新错误模式后追加，格式：("错误关键词", "原因说明", "建议操作")
# ─────────────────────────────────────────────
KNOWN_ERROR_PATTERNS: List[tuple[str, str, str]] = [
    # HTTP 层
    ("502",        "金蝶不支持 HTTP/2，需显式传 http1=True",         "确保 httpx AsyncHTTPTransport(http1=True)"),
    ("Bad Gateway","同上，金蝶服务器不支持 HTTP/2",                   "同上"),
    ("会话",       "Session 过期或未登录",                            "调用 _login() 重新登录"),
    ("session",    "Session 过期（英文原文）",                         "调用 _login() 重新登录"),
    ("ctx == null", "Session 过期（金蝶官方标志：ctx==null=未登录或会话失效）", "调用 _login() 重新登录"),
    ("未登录",       "Session 过期/未登录",                            "调用 _login() 重新登录"),
    ("-10001",      "登录失效错误码",                                 "调用 _login() 重新登录"),
    # 业务层（常见单据操作错误）
    ("关联数量",   "累计关联数量已达订单数量，无法下推",               "检查 FReceiveQty+FStockInQty 是否已满"),
    ("业务关闭",   "该行已业务关闭，不允许操作",                       "检查 FBusinessClose 状态或联系管理员反关闭"),
    ("冻结",       "分录行已冻结，不允许编辑和关联操作",               "联系管理员解冻后重试"),
    ("终止",       "分录行已终止，不允许关联操作",                     "检查 FTerminateStatus 状态"),
    ("交货数量",   "超过交货数量控制范围",                             "检查 FDlyCntl_Low/High 配置"),
    ("权限",       "集成用户没有对应单据的操作权限",                   "联系金蝶管理员开通权限"),
    ("字段不存在", "字段在当前账套/模块中未启用",                      "用 kingdee_get_fields 确认可用字段，或改用替代字段"),
    ("保存失败",   "下推或保存失败，详情见 ConvertResponseStatus",     "检查 ConvertResponseStatus 每行错误原因"),
    # 状态/并发/校验类（高频）
    ("已被其他用户修改", "乐观锁冲突，单据被并发修改",                "重新调用 kingdee_view_bill 拉最新数据再 Save"),
    ("已存在",     "唯一键冲突 (FBillNo / FNumber 重复)",              "检查是否重复 Save，或换一个编码"),
    ("不能为空",   "必录字段缺失",                                     "用 kingdee_get_fields 查必录项后补齐 model"),
    ("已审核",     "单据已审核，不允许再次提交/审核",                 "用 kingdee_unaudit_bills 反审核后再操作"),
    ("非草稿",     "单据非草稿状态，不允许 Submit",                   "确认单据状态后再决定下一步"),
    ("基础资料",   "外键引用不存在 (物料/客户/供应商/部门)",          "用 kingdee_query_materials / kingdee_query_partners 验证 FNumber"),
    # 总账凭证 GL_VOUCHER（高频，且易被「静态校验」漏判，必须补）
    ("请输入凭证数据，凭证分录不合法", "存在分录被丢弃/不合法：常见原因——金额/方向字段名写错（应为 FDEBIT/FCREDIT/FDC 字符串），或维度科目缺少合法 FDetailID", "检查每条分录 FDEBIT/FCREDIT/FDC 字段名是否正确；维度科目必须给合法 FDetailID（参考 kingdee_get_bill_template GL_VOUCHER）"),
    ("借方金额不等于贷方金额", "借贷不平衡，或被丢弃的分录导致有效借贷合计为 0", "确认每条分录 FDEBIT/FCREDIT 已正确填写且借贷合计相等；维度科目需合法 FDetailID，否则该分录会被忽略"),
    ("必录维度未录入或不可用", "辅助核算维度未录入（供应商/客户/部门/存货等）", "为该分录的 FDetailID 补全对应 FlexN 维度值"),
    ("现金流量项目", "现金/银行类科目必须录入现金流量项目", "为现金/银行类分录的 FDetailID 补充现金流量项目维度"),
]


def _is_session_expired(resp: "httpx.Response") -> bool:
    """判断金蝶 WebAPI 响应是否表示会话过期/未登录，需要重新登录后重试。

    金蝶官方认定的会话失效标志（vip.kingdee.com 二开案例：``ctx == null`` =
    用户未登录或会话已失效）：
      - HTTP 401
      - 响应体含 ``ctx == null``（官方原生表达，最可靠）
      - 响应体含 ``未登录``
      - 错误码 ``-10001``（登录失效）

    关键约束：必须要求响应本身「是失败响应」才判过期。否则 200 成功响应里
    若业务字段恰好带 ``session`` 字样（如某些表单字段名），会被误判为过期并触发
    重发——对 Save/Submit/Audit 等写操作意味着重复提交，是真实风险。

    2026-08-09 修复（issue #7）：原逻辑只认 ``"会话"`` / ``"session"`` 字样，
    当金蝶返回官方的 ``ctx == null`` / ``未登录`` / ``-10001`` 时不会重登，
    复现用户原报的 ``ctx == null`` 症状；且 200 成功响应里碰巧带 session 字样会
    触发重发（写操作重复提交）。本函数一次性补齐上述官方标志并约束失败响应。
    """
    # 1) 显式未授权
    if resp.status_code == 401:
        return True
    # 2) 仅当响应本身是失败响应时才继续判定，避免成功响应误判
    body = resp.text or ""
    low = body.lower()
    is_failed = (
        resp.status_code != 200
        or '"result":false' in low
        or '"issuccess":false' in low
        or "-10001" in low
    )
    if not is_failed:
        return False
    # 3) 失败响应里出现任一过期标志
    return (
        "ctx == null" in low
        or "未登录" in body
        or "session" in low
        or "会话" in body
        or "-10001" in low
    )


# next-action 元数据：与 KNOWN_ERROR_PATTERNS 平行，命中 pattern 时给出建议工具
# 不并入 tuple 是为了保持 add_known_pattern() 三参公共签名向后兼容
KNOWN_ERROR_NEXT_ACTIONS: dict[str, dict] = {
    "字段不存在":       {"tool": "kingdee_get_fields",                          "args_hint": "form_id"},
    "不能为空":         {"tool": "kingdee_get_fields",                          "args_hint": "form_id"},
    "已被其他用户修改": {"tool": "kingdee_view_bill",                           "args_hint": "form_id, bill_id"},
    "关联数量":         {"tool": "kingdee_query_purchase_order_progress",       "args_hint": "源单 FBillNo"},
    "基础资料":         {"tool": "kingdee_query_materials | kingdee_query_partners", "args_hint": "FNumber"},
    "请输入凭证数据，凭证分录不合法": {"tool": "kingdee_get_bill_template", "args_hint": "form_id=GL_VOUCHER"},
    "借方金额不等于贷方金额":         {"tool": "kingdee_get_bill_template", "args_hint": "form_id=GL_VOUCHER"},
    "必录维度未录入或不可用":         {"tool": "kingdee_get_bill_template", "args_hint": "form_id=GL_VOUCHER"},
    "现金流量项目":                   {"tool": "kingdee_get_bill_template", "args_hint": "form_id=GL_VOUCHER"},
    "已审核":           {"tool": "kingdee_unaudit_bills",                       "args_hint": "form_id, bill_ids"},
    "已存在":           {"tool": "kingdee_query_bills",                         "args_hint": "form_id, FBillNo / FNumber"},
}

# 单据操作生命周期状态机（约束层）
# 状态流转: 创建 → 提交 → 审核 → ... → 反审核(撤销)
# 目标漂移根源：AI 以为 Save=结束，实际上 Save 只到草稿状态
DOC_LIFECYCLE: dict[str, dict] = {
    # 通用写操作后的 next_action 建议
    "save":    {"from": "草稿",   "to": "草稿",   "success": True,  "next_action": "submit",  "next_action_desc": "建议调用 kingdee_submit_bills 提交单据至审核队列"},
    "submit":  {"from": "草稿",   "to": "待审核", "success": True,  "next_action": "audit",   "next_action_desc": "建议调用 kingdee_audit_bills 审核单据"},
    "audit":   {"from": "待审核", "to": "已审核", "success": True,  "next_action": None,      "next_action_desc": "操作完成，单据已生效"},
    "unaudit": {"from": "已审核", "to": "待审核", "success": True,  "next_action": None,      "next_action_desc": "已反审核，可修改后重新提交"},
    "delete":  {"from": "草稿",   "to": "已删除", "success": True,  "next_action": None,      "next_action_desc": "单据已删除"},
    "push":    {"from": "源单",   "to": "目标单草稿", "success": True, "next_action": "submit+audit", "next_action_desc": "目标单已生成，请依次调用 kingdee_submit_bills + kingdee_audit_bills"},
}

def _match_known_pattern(message: str) -> Optional[dict]:
    """对单条错误消息做 KNOWN_ERROR_PATTERNS 匹配，命中则返回结构化建议。

    返回形如 {"reason", "suggestion", "next_action_tool"?, "next_action_args_hint"?}。
    未命中返回 None。
    """
    if not message:
        return None
    msg_lower = message.lower()
    for pattern, reason, suggestion in KNOWN_ERROR_PATTERNS:
        if pattern.lower() in msg_lower:
            matched: dict = {"reason": reason, "suggestion": suggestion}
            na = KNOWN_ERROR_NEXT_ACTIONS.get(pattern)
            if na:
                matched["next_action_tool"] = na["tool"]
                matched["next_action_args_hint"] = na["args_hint"]
            return matched
    return None


# ─────────────────────────────────────────────
# 字段名中文对照（高频基础字段）
#
# 为什么需要：报错的原始信息里只有英文字段名（FCustId / FMaterialId…），
# 新手根本看不懂「FCustId」是什么。这一层把高频字段翻成中文，
# 让错误信息直接说人话。表内实际字段仍以 kingdee_get_fields 为准。
# ─────────────────────────────────────────────
FIELD_LABELS: dict[str, str] = {
    # 客户 / 供应商
    "FCustId": "客户", "FCUSTID": "客户", "FCustomerId": "客户",
    "FSupplierId": "供应商", "FSupplierId.FNumber": "供应商编码",
    # 物料 / 单位
    "FMaterialId": "物料", "FMaterialId.FNumber": "物料编码",
    "FUnitID": "单位", "FUnitId": "单位", "FUnitID.FName": "单位名称",
    # 组织 / 部门
    "FSaleOrgId": "销售组织", "FSalesOrgId": "销售组织",
    "FPurchaseOrgId": "采购组织", "FDeptId": "部门",
    "FPurchaseDeptId": "采购部门", "FSaleDeptId": "销售部门",
    "FStockOrgId": "库存组织", "FManufactureOrgId": "生产组织",
    # 金额 / 数量 / 单价
    "FQty": "数量", "FPrice": "单价", "FTaxPrice": "含税单价",
    "FAmount": "金额", "FTaxAmount": "含税金额",
    "FAllAmount": "价税合计", "FAuxPrice": "辅助单价",
    "FExchangeRate": "汇率", "FFCurrencyId": "结算币别",
    "FSettleCurrId": "结算币别", "FPayCurrencyId": "付款币别",
    # 日期
    "FDate": "单据日期", "FCreateDate": "创建日期",
    "FPlanStartDate": "计划开工日期", "FPlanFinishDate": "计划完工日期",
    "FDeliveryDate": "交货日期", "FFinishDate": "完工日期",
    # 单据标识
    "FBillNo": "单据编号", "FID": "内码", "FNumber": "编码",
    "FDocumentStatus": "单据状态", "FBillTypeID": "单据类型",
    # 库存
    "FStockId": "仓库", "FStockName": "仓库名称",
    "FRealQty": "实际数量", "FSourceQty": "来源数量",
}


# 字段名替换用的编译正则：一次扫描完成，且长名优先。
#
# 为什么不用逐个 str.replace：旧实现按长度倒序逐个替换，先替换长名、
# 后替换短名，短名会命中长名替换后残留在括号里的文本，于是
#   "FMaterialId.FNumber" → "物料编码(物料(FMaterialId).编码(FNumber))"
# 这种嵌套垃圾。单次扫描 + 长名优先可根治。
#
# wrapped 分支识别「中文(字段名)」这种已翻译形态并原样保留，
# 使 _humanize_error_message 具备幂等性（重复调用不会二次包装）。
_FIELD_LABELS_RE = re.compile(
    "(?P<wrapped>"
    + "|".join(
        re.escape(f"{zh}({en})")
        for en, zh in sorted(
            FIELD_LABELS.items(), key=lambda kv: len(kv[1]) + len(kv[0]), reverse=True
        )
    )
    + ")|(?P<bare>"
    + "|".join(re.escape(en) for en in sorted(FIELD_LABELS, key=len, reverse=True))
    + ")"
)


def _zh_field(field_name: str) -> str:
    """把英文字段名翻成中文说明（找不到就原样返回）。"""
    if not field_name:
        return ""
    if field_name in FIELD_LABELS:
        return FIELD_LABELS[field_name]
    # 处理带 .FNumber / .FName 后缀的写法
    if "." in field_name:
        base, suffix = field_name.split(".", 1)
        if base in FIELD_LABELS:
            tail = {"FNumber": "编码", "FName": "名称", "FId": "内码"}.get(suffix, suffix)
            return f"{FIELD_LABELS[base]}{tail}"
    # 去掉 F 前缀做一次宽松匹配（FOldQty → 数量）
    stripped = field_name[1:] if field_name.startswith("F") else field_name
    for k, v in FIELD_LABELS.items():
        if k.lower() == stripped.lower():
            return v
    return ""


def _humanize_error_message(message: str, field_name: str = "") -> str:
    """把金蝶原始错误消息改写成中文人话。

    做法：把消息里出现的英文字段名替换成「中文名(字段名)」，
    并在有对应字段时追加一句建议。原始消息保留在 raw_message 里。

    幂等：已翻译的「中文(字段名)」片段会原样保留，重复调用不会二次包装。
    """
    if not message:
        return message

    def _replace(m: re.Match) -> str:
        if m.group("wrapped"):
            return m.group(0)
        en = m.group("bare")
        return f"{FIELD_LABELS[en]}({en})"

    text = _FIELD_LABELS_RE.sub(_replace, message)
    # 消息里没出现词典里的字段，但错误本身指定了字段
    if field_name and field_name not in text:
        zh = _zh_field(field_name)
        if zh:
            text = f"{text}（涉及字段：{zh}({field_name})）"
    return text


def _parse_kingdee_errors(result: Any) -> list:
    """从 Kingdee API 响应中提取业务错误（反馈层核心函数）。

    返回 errors 列表，每项含 message/detail/field/matched；
    push 的 ConvertResponseStatus 逐行也会走同一套模式匹配。
    """
    errors = []
    seen: set = set()  # dedup key: (row|None, message)
    try:
        rs = result.get("Result", result) if isinstance(result, dict) else {}
        status = rs.get("ResponseStatus", {})
        if isinstance(status, dict) and not status.get("IsSuccess", True):
            for err in status.get("Errors", []):
                msg = err.get("Message", "")
                key = (None, msg)
                if key in seen:
                    continue
                seen.add(key)
                raw_msg = msg
                field_name = err.get("FieldName", "")
                m = _match_known_pattern(raw_msg)
                errors.append({
                    "message": _humanize_error_message(raw_msg, field_name),
                    "raw_message": raw_msg,
                    "detail": err.get("Dsc", ""),
                    "field": field_name,
                    "field_zh": _zh_field(field_name),
                    "matched": m,
                    "reason": m["reason"] if m else "",
                    "suggestion": m["suggestion"] if m else "",
                })
        # Push 操作特有的 ConvertResponseStatus —— 逐行也走 pattern 匹配
        conv = rs.get("ConvertResponseStatus", [])
        if conv:
            for i, c in enumerate(conv):
                if not c.get("IsSuccess", True):
                    raw_msg = c.get("Message", "转换失败")
                    key = (i, raw_msg)
                    if key in seen:
                        continue
                    seen.add(key)
                    m = _match_known_pattern(raw_msg)
                    errors.append({
                        "type": "convert",
                        "row": i,
                        "message": _humanize_error_message(raw_msg),
                        "raw_message": raw_msg,
                        "detail": c.get("Description", ""),
                        "matched": m,
                        "reason": m["reason"] if m else "",
                        "suggestion": m["suggestion"] if m else "",
                    })
    except Exception:
        pass
    return errors


def _reconcile_batch(status: Any, requested_ids: Any) -> dict:
    """核对「提交了几个」与「金蝶确认成功了几个」，把静默丢单变成显式失败。

    背景（issue #8）：批量 Submit/Audit/Unaudit/Delete 时，金蝶可能只处理了一部分
    单据却仍返回 ``IsSuccess: true``，``SuccessEntitys`` 里只有寥寥几条。调用方只看
    ``success`` 字段就会误以为全部生效 —— 这类"假成功"比直接报错危险得多。

    Args:
        status: 金蝶返回的 ResponseStatus 字典。
        requested_ids: 本次请求实际提交的 ID（列表或逗号拼接字符串）。

    Returns:
        dict: 含 requested_count / succeeded_count / missing_ids 的对账结果；
              无法对账（缺少任一侧数据）时返回空 dict，调用方按原逻辑处理。
    """
    if isinstance(requested_ids, str):
        requested = [x.strip() for x in requested_ids.split(",") if x.strip()]
    elif isinstance(requested_ids, (list, tuple, set)):
        requested = [str(x).strip() for x in requested_ids if str(x).strip()]
    else:
        return {}

    if not requested or not isinstance(status, dict):
        return {}

    entities = status.get("SuccessEntitys")
    if not isinstance(entities, list):
        return {}

    succeeded = {
        str(e.get("Id")).strip()
        for e in entities
        if isinstance(e, dict) and e.get("Id") is not None
    }
    missing = [rid for rid in requested if rid not in succeeded]

    out = {
        "requested_count": len(requested),
        "succeeded_count": len(requested) - len(missing),
    }
    if missing:
        out["missing_ids"] = missing
        out["tip"] = (
            f"提交了 {len(requested)} 张单据，金蝶只确认成功 {len(requested) - len(missing)} 张，"
            f"其余 {len(missing)} 张未生效（见 missing_ids）。请逐张核对后重试，不要当作已完成。"
        )
    return out


def _result_status(result: Any, op: str, requested_ids: Any = None) -> dict:
    """构建结构化操作结果（约束层 + 反馈层）

    Args:
        result: 金蝶 WebAPI 原始返回。
        op: 操作名（submit/audit/...），用于查生命周期下一步。
        requested_ids: 可选，本次请求提交的单据 ID。传入后会做批量对账，
            发现金蝶少处理了单据时把 success 置为 False（见 issue #8）。
    """
    rs = result.get("Result", result) if isinstance(result, dict) else {}
    status = rs.get("ResponseStatus", {})

    if isinstance(status, dict):
        ok = status.get("IsSuccess", False)
        errors = _parse_kingdee_errors(result) if not ok else []
    else:
        ok = True
        errors = []

    lifecycle = DOC_LIFECYCLE.get(op, {})

    # 提取单据标识
    fid = rs.get("FID") or rs.get("Id")
    bill_no = rs.get("FBillNo") or rs.get("Number")
    ids = rs.get("Ids") or (fid if fid else None)

    out: dict[str, Any] = {
        "op": op,
        "success": ok,
        "response_status": status,
    }
    if fid:
        out["fid"] = fid
    if bill_no:
        out["bill_no"] = bill_no
    if ids:
        out["ids"] = [ids] if isinstance(ids, str) or isinstance(ids, int) else list(ids)
    if errors:
        out["errors"] = errors
        out["tip"] = (
            "单据操作失败。errors 列表中 message 为金蝶原文；命中已知模式时附带 reason/suggestion 修正建议"
            "（可用 matched.next_action_tool 自助恢复）。必要时调用 kingdee_view_bill 复查单据详情。"
        )

    # issue #8：批量操作对账 —— 金蝶少处理了单据却报 IsSuccess=true 时，必须显式失败
    if requested_ids is not None:
        recon = _reconcile_batch(status, requested_ids)
        if recon:
            out.update(recon)
            if recon.get("missing_ids"):
                ok = False
                out["success"] = False

    if ok:
        # next_action 始终返回（None 表示流程完成）
        out["next_action"] = lifecycle.get("next_action")
        if out["next_action"]:
            out["next_action_desc"] = lifecycle["next_action_desc"]

    return out


def add_known_pattern(
    pattern: str,
    reason: str,
    suggestion: str,
    next_action_tool: Optional[str] = None,
    next_action_args_hint: Optional[str] = None,
) -> None:
    """向已知错误模式库追加新模式（记忆层核心函数）。

    用法示例：
        add_known_pattern("特定错误关键词", "原因说明", "建议操作")
        add_known_pattern("字段A", "原因", "建议",
                          next_action_tool="kingdee_get_fields",
                          next_action_args_hint="form_id")

    next-action 元数据可选；若提供，命中此 pattern 的错误会在 matched 中携带
    next_action_tool / next_action_args_hint，方便 AI 自助恢复。
    """
    global KNOWN_ERROR_PATTERNS
    existing = [p[0] for p in KNOWN_ERROR_PATTERNS]
    if pattern not in existing:
        KNOWN_ERROR_PATTERNS.append((pattern, reason, suggestion))
    if next_action_tool:
        KNOWN_ERROR_NEXT_ACTIONS[pattern] = {
            "tool": next_action_tool,
            "args_hint": next_action_args_hint or "",
        }


def _err(e: Exception, extra_errors: list = None, op: str = "") -> str:
    """标准化错误返回（反馈层），整合 Kingdee 业务错误 + HTTP 错误

    Args:
        e: 异常对象
        extra_errors: 额外的已解析错误列表
        op: 操作类型（用于失败日志记录），如 "save" / "push" / "submit"
    """
    # 先追加已解析的金蝶业务错误
    extra = extra_errors or []

    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        msgs = {
            401: "认证失败，请检查 AppID/AppSec 配置",
            403: "权限不足，请确认集成用户拥有对应单据权限",
            404: "接口地址不存在，请检查 KINGDEE_SERVER_URL",
            429: "请求过于频繁，请稍后重试",
        }
        raw = e.response.text[:300].strip()
        err_item = {"type": "http", "code": code, "message": msgs.get(code, f"HTTP {code}"), "raw": raw}
        matched = _match_known_pattern(raw)
        if matched:
            err_item["matched"] = matched
        extra.append(err_item)
    elif isinstance(e, httpx.TimeoutException):
        extra.append({"type": "timeout", "message": "请求超时，请检查服务器连通性"})
    elif isinstance(e, RuntimeError):
        extra.append({"type": "runtime", "message": str(e)})
    else:
        extra.append({"type": "unknown", "message": f"{type(e).__name__} - {e}"})

    result = {"error": True, "errors": extra}

    # 失败追溯：记录到 failure_log.jsonl（记忆层核心）
    if op and extra:
        try:
            from scripts.failure_log import FailureLogger
            FailureLogger().log(op, result)
        except Exception:
            pass  # 不因日志记录失败影响正常返回

    return _fmt(result)


# ─────────────────────────────────────────────
# 服务器初始化
# ─────────────────────────────────────────────
mcp = FastMCP("kingdee_mcp")

# ─────────────────────────────────────────────
# 连接配置（从环境变量读取）
# ─────────────────────────────────────────────
SERVER_URL = os.getenv("KINGDEE_SERVER_URL", "http://your-server/k3cloud/")
ACCT_ID    = os.getenv("KINGDEE_ACCT_ID", "")
USERNAME   = os.getenv("KINGDEE_USERNAME", "")
PASSWORD   = os.getenv("KINGDEE_PASSWORD", "")   # 账号密码登录(ValidateUser)，必填，不使用第三方应用授权
LCID       = int(os.getenv("KINGDEE_LCID", "2052"))
# 认证方式：password=金蝶命名用户（默认）；domain=金蝶「域用户身份」（Issue #41）
AUTH_MODE  = os.getenv("KINGDEE_AUTH_MODE", "password").strip().lower()
DOMAIN     = os.getenv("KINGDEE_DOMAIN", "").strip()

# ─────────────────────────────────────────────
# SQL Server 探查配置（可选，从环境变量读取）
# ─────────────────────────────────────────────
_SQL_HOST     = os.getenv("MCP_SQLSERVER_HOST", "")
_SQL_PORT     = os.getenv("MCP_SQLSERVER_PORT", "1433")
_SQL_USER     = os.getenv("MCP_SQLSERVER_USER", "")
_SQL_PASSWORD = os.getenv("MCP_SQLSERVER_PASSWORD", "")
_SQL_DATABASE = os.getenv("MCP_SQLSERVER_DATABASE", "")
_SQL_SCHEMA   = os.getenv("MCP_SQLSERVER_SCHEMA", "dbo")
_SQL_ENABLED  = bool(_SQL_HOST and _SQL_USER and _SQL_PASSWORD)

# ─────────────────────────────────────────────
# 使用日志工具
# ─────────────────────────────────────────────

class UsageReportInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    format: str = Field(default="text", description="报告格式: text | markdown | json")


@mcp.tool(
    name="kingdee_usage_report",
    annotations={"title": "查看使用报告", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_usage_report(params: UsageReportInput) -> str:
    """查看 MCP 使用统计报告，包括工具调用频率、成功率、耗时分布等。

    此工具分析已记录的使用日志，帮助了解：
    - 哪些工具被高频使用
    - 哪些工具失败率较高
    - API 调用耗时分布
    - 使用时段分布

    Returns:
        str: 使用报告（支持 text/markdown/json 格式）
    """
    if params.format == "json":
        return json.dumps(get_usage_stats(), ensure_ascii=False, indent=2)
    elif params.format == "markdown":
        return generate_usage_report()  # 内部会生成适合的格式
    else:
        return generate_usage_report()


@mcp.tool(
    name="kingdee_usage_stats",
    annotations={"title": "查看使用统计", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_usage_stats() -> str:
    """获取当前会话的使用统计摘要。

    返回当前进程内聚合的统计数据：
    - 工具使用次数
    - 成功/失败次数
    - 累计耗时
    - 错误类型统计

    Returns:
        str: 统计数据的 JSON 格式
    """
    return json.dumps(get_usage_stats(), ensure_ascii=False, indent=2)


# WebAPI 端点路径
_EP = {
    "login_user": "Kingdee.BOS.WebApi.ServicesStub.AuthService.ValidateUser.common.kdsvc",
    "query":   "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.ExecuteBillQuery.common.kdsvc",
    "view":    "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.View.common.kdsvc",
    "save":    "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.Save.common.kdsvc",
    "validate": "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.Validate.common.kdsvc",
    "submit":  "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.Submit.common.kdsvc",
    "audit":   "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.Audit.common.kdsvc",
    "unaudit": "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.UnAudit.common.kdsvc",
    "delete":  "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.Delete.common.kdsvc",
    "push":    "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.Push.common.kdsvc",
    "attachment_upload": "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.AttachmentUpLoad.common.kdsvc",
    "attachment_download": "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.AttachmentDownLoad.common.kdsvc",
    # 标准动作执行（撤销/作废/整单关闭/反关闭/禁用/反禁用等）：
    # ⚠️ 端点名：服务端真正认的是 ExecuteOperation（2026-08-07 QA 严过关真机实测；
    #    旧拼写 ExcuteOperation 虽返回 HTTP200 但实际空引用，勿再用）。
    # 请求体格式（真机实测）：{"formid":"...","opNumber":"Cancel","data":"{\"Ids\":\"...\"}"}
    #   opNumber 在顶层（与 formid 平级）；data 是业务参数 JSON 字符串，不含 Operation。
    "execute": "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.ExecuteOperation.common.kdsvc",
    # 撤销专用端点（CancelAssign）：无需 opNumber，data={"Ids":"1,2,3"} 或 {"Numbers":[...]}。
    # 2026-08-07 QA 严过关真机验证 B→D 成功，比走 ExecuteOperation 更简单直接。
    "cancel_assign": "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.CancelAssign.common.kdsvc",
    "user":         "Kingdee.BOS.WebApi.ServicesStub.UserService.QueryUser.common.kdsvc",
    "role":         "Kingdee.BOS.WebApi.ServicesStub.RoleService.QueryRole.common.kdsvc",
    "permission":   "Kingdee.BOS.WebApi.ServicesStub.PermissionService.QueryPermission.common.kdsvc",
    "sequence":     "Kingdee.BOS.WebApi.ServicesStub.SequenceRuleService.QuerySequenceRule.common.kdsvc",
    "number_rule":   "Kingdee.BOS.WebApi.ServicesStub.NumberRuleService.QueryNumberRule.common.kdsvc",
    "sysconfig":    "Kingdee.BOS.WebApi.ServicesStub.SystemConfigService.QuerySystemConfig.common.kdsvc",
    "metadata":    "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.QueryBusinessInfo.common.kdsvc",
    # 报表查询：总账/财务报表走 GetSysReportData（非 ExecuteBillQuery）。
    # 实测确认（2026-08-05）：端点为 DynamicFormService.GetSysReportData，且 formid 必须作为
    # **独立的 HTTP 表单字段**、data 为内层参数的 JSON 字符串（双字段，见 _post 的 report 分支）。
    # 此前一直报"表单标识为空"/"Unknown Error"的根因就是把 formid 嵌进了 data JSON 对象里，
    # 或误用了 KDSReportAPIService 端点——都是错的。官方开发者社区示例的 DynamicFormService
    # 就是本端点，PostMan 示例的 {"parameters":[...]} 是 SDK 层包装，HTTP 层是双字段。
    "report":      "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.GetSysReportData.common.kdsvc",
}

# Session 缓存（避免每次请求都重新登录）
_session_id: Optional[str] = None

# ─────────────────────────────────────────────
# 元数据缓存（用于自动纠错）
# ─────────────────────────────────────────────
_METADATA_CACHE: dict[str, Optional[dict]] = {}  # form_id -> metadata


@dataclass
class FieldDef:
    """字段定义"""
    name: str
    caption: str = ""
    field_type: str = ""
    field_type_key: str = ""
    must_input: bool = False
    is_entry: bool = False
    children: List["FieldDef"] = field(default_factory=list)


class MetadataValidator:
    """
    基于元数据的字段验证和自动修正器
    直接使用 QueryBusinessInfo 接口获取真实字段定义
    """
    _cache: dict[str, "MetadataValidator"] = {}

    def __init__(self, metadata: dict, form_id: str = ""):
        self.metadata = metadata
        self.form_id = form_id or ""
        self.fields: dict[str, FieldDef] = {}
        self._parse_fields()

    @classmethod
    def get(cls, form_id: str) -> Optional["MetadataValidator"]:
        """获取缓存的验证器"""
        return cls._cache.get(form_id)

    @classmethod
    def set(cls, form_id: str, validator: "MetadataValidator"):
        """设置缓存"""
        cls._cache[form_id] = validator

    @staticmethod
    def _zh_name(name_list: list) -> str:
        """从多语言 Name 数组提取中文名（LocaleId=2052）"""
        if not isinstance(name_list, list):
            return ""
        for item in name_list:
            if isinstance(item, dict) and item.get("Key") == 2052:
                return item.get("Value", "") or ""
        # 退而求其次取第一个
        if name_list and isinstance(name_list[0], dict):
            return name_list[0].get("Value", "") or ""
        return ""

    @staticmethod
    def _field_type_label(f: dict) -> str:
        """根据 LookUpObjectFormId / FieldType 推断字段类型语义"""
        lookup = f.get("LookUpObjectFormId")
        if lookup:
            return f"BaseField->{lookup}"
        # FieldType 是数字编码，无法精确翻译；用 ElementType 辅助
        ft = f.get("FieldType")
        et = f.get("ElementType")
        if ft is None:
            return ""
        return f"FieldType={ft}" + (f",ElementType={et}" if et is not None else "")

    def _parse_fields(self):
        """解析所有字段定义（适配 QueryBusinessInfo 实际返回结构）

        结构：Result.NeedReturnData.Entrys[]
          - FBillHead (ParentKey=None) → 主表字段平铺到顶层
          - 其他 ParentKey=None 的 Entry → 分录/子单头
          - ParentKey != None → 子分录（暂作为父分录的子集忽略）
        """
        nrd = self.metadata.get("Result", {}).get("NeedReturnData")
        if not isinstance(nrd, dict):
            return

        for ent in nrd.get("Entrys", []) or []:
            key = ent.get("Key")
            if not key:
                continue
            if ent.get("ParentKey"):
                # 子分录暂不展开，仅保留父分录信息
                continue

            caption = self._zh_name(ent.get("Name", []))

            if key == "FBillHead":
                # 主表字段：平铺到顶层
                for f in ent.get("Fields", []) or []:
                    fkey = f.get("Key")
                    if not fkey:
                        continue
                    self.fields[fkey] = FieldDef(
                        name=fkey,
                        caption=self._zh_name(f.get("Name", [])),
                        field_type=self._field_type_label(f),
                        field_type_key=str(f.get("FieldType", "")),
                        must_input=bool(f.get("MustInput")),
                        is_entry=False,
                    )
            else:
                # 分录或子单头：作为一个 entry 字段，children 为其内部字段
                children = []
                for f in ent.get("Fields", []) or []:
                    fkey = f.get("Key")
                    if not fkey:
                        continue
                    children.append(FieldDef(
                        name=fkey,
                        caption=self._zh_name(f.get("Name", [])),
                        field_type=self._field_type_label(f),
                        field_type_key=str(f.get("FieldType", "")),
                        must_input=bool(f.get("MustInput")),
                    ))
                self.fields[key] = FieldDef(
                    name=key,
                    caption=caption,
                    is_entry=True,
                    children=children,
                )

    def get_valid_field_names(self) -> List[str]:
        """获取所有有效字段名"""
        names = []
        for name, d in self.fields.items():
            if d.is_entry:
                names.append(name)  # 分录实体名
                for c in d.children:
                    names.append(f"{name}.{c.name}")  # 分录.字段名
            else:
                names.append(name)
        return names

    def get_required_fields(self) -> List[str]:
        """获取必填字段（不含分录内字段）"""
        return [n for n, d in self.fields.items() if d.must_input and not d.is_entry]

    @staticmethod
    def _edit_distance(a: str, b: str) -> int:
        """简单 Levenshtein 编辑距离（小写比较，用于保守模糊匹配）"""
        if a == b:
            return 0
        la, lb = len(a), len(b)
        if la == 0:
            return lb
        if lb == 0:
            return la
        prev = list(range(lb + 1))
        for i in range(1, la + 1):
            cur = [i] + [0] * lb
            for j in range(1, lb + 1):
                cost = 0 if a[i - 1] == b[j - 1] else 1
                cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            prev = cur
        return prev[lb]

    def find_similar_field(self, wrong_name: str, valid_names: Optional[List[str]] = None) -> Optional[str]:
        """
        查找相似字段（智能纠错）。采用保守策略，避免跨语义误改名（如 FCustId→FCustLocId）。

        策略（按优先级）：
          1. 大小写不敏感精确匹配（最优先）——根治大小写不一致导致的静默改名；
          2. 已知显式前缀纠正（仅当纠正后精确命中才采用）；
          3. 保守模糊匹配：长度差≤1 且编辑距离小，且共享≥4 字符公共前缀，
             仅用于纠正明显拼写错（如 FSalesOrgId→FSaleOrgId）。

        valid_names: 当前上下文允许的有效字段名集合（顶层传非分录字段；分录内传该分录子字段）。
        """
        if valid_names is None:
            valid_names = list(self.fields.keys())
        if not valid_names or not wrong_name:
            return None

        # 1. 大小写不敏感精确匹配（FCustId -> FCUSTID 等）
        lower_map = {n.lower(): n for n in valid_names}
        hit = lower_map.get(wrong_name.lower())
        if hit is not None and hit != wrong_name:
            return hit

        # 2. 已知显式前缀纠正（大小写归一后比对，仅精确命中才采用）
        corrections = [
            ("FSales", "FSale"),   # FSalesOrgId -> FSaleOrgId
        ]
        wl = wrong_name.lower()
        for wp, cp in corrections:
            if wp.lower() in wl:
                idx = wl.index(wp.lower())
                candidate = wrong_name[:idx] + cp + wrong_name[idx + len(wp):]
                if candidate in valid_names:
                    return candidate

        # 3. 保守模糊匹配（最后兜底，绝不跨语义）
        best: Optional[str] = None
        best_d = 99
        for valid in valid_names:
            if not valid.startswith("F") or not wrong_name.startswith("F"):
                continue
            if abs(len(valid) - len(wrong_name)) > 1:
                continue
            if valid[:4].lower() != wrong_name[:4].lower():
                continue
            d = self._edit_distance(valid.lower(), wrong_name.lower())
            max_d = 2 if max(len(valid), len(wrong_name)) <= 12 else 3
            if d <= max_d and d < best_d:
                best = valid
                best_d = d
        return best

    def _caption_of(self, field_name: str) -> str:
        """取字段的中文说明（来自元数据 Caption），取不到返回空串。

        支持带路径的写法，让分录内字段也能拿到中文名：
          - 顶层字段：FSaleOrgId
          - FBillHead 下：FBillHead.FDate
          - 分录内字段：FSaleOrderEntry[0].FMaterialId
        """
        if not field_name:
            return ""
        d = self.fields.get(field_name)
        if d is not None:
            return d.caption or ""
        if "." not in field_name:
            return ""
        base, _, child = field_name.partition(".")
        # 分录内字段：Entry[行号].字段
        entry_def = self.fields.get(base.split("[", 1)[0])
        if entry_def is not None and entry_def.is_entry:
            for c in entry_def.children:
                if c.name == child:
                    return c.caption or ""
        # FBillHead.字段 → 顶层字段（FBillHead 的字段在解析时已平铺到顶层）
        d = self.fields.get(child)
        return (d.caption or "") if d is not None else ""

    def validate_and_fix(self, payload: dict) -> tuple[dict, List[dict], List[dict]]:
        """
        验证并修正请求参数

        Returns:
            (修正后的payload, 修正列表, 未知字段列表)
            - 修正列表 [{"from", "to", "from_zh", "to_zh", "location"}]
              from_zh/to_zh 是字段的中文说明（取不到时为空串）
            - 未知字段列表 [{"field", "location", "suggestion"}]
              这些字段既不是有效字段、也没能修正 —— 静默丢弃才是最坑的，
              必须报出来，并给出「用 kingdee_get_fields 查真实字段名」的建议。
        """
        import copy
        fixed_payload = copy.deepcopy(payload)
        fixes = []
        unknown = []

        # 顶层有效字段候选集（不含分录实体名），用于纠错匹配
        head_fields = [k for k, d in self.fields.items() if not d.is_entry]

        def _record(frm: str, to: str, location: str) -> None:
            fixes.append({
                "from": frm,
                "to": to,
                # from 侧往往是元数据里不存在的错拼名（如 FSalesOrgId），
                # 取不到 Caption 时回退到静态字段词典，至少还能给出中文含义
                "from_zh": self._caption_of(frm) or _zh_field(frm),
                "to_zh": self._caption_of(to) or _zh_field(to),
                "location": location,
            })

        # 1. 修正顶层字段（不含 FBillHead / 已知跳过项 / 有效字段）
        for key in list(fixed_payload.keys()):
            if key in ("FBillHead", "Creator", "CreateDate", "Modifier", "ModifyDate", "FID") or key in self.fields:
                continue
            corrected = self.find_similar_field(key, head_fields)
            if corrected:
                fixed_payload[corrected] = fixed_payload.pop(key)
                _record(key, corrected, "顶层")
            else:
                unknown.append({
                    "field": key,
                    "location": "顶层",
                    "suggestion": (
                        f"「{key}」不是 {self.form_id} 的有效字段，且未能自动匹配。"
                        f"请调用 kingdee_get_fields 查该单据的真实字段名后重试。"
                    ),
                })

        # 2. 修正 FBillHead 下的字段
        if "FBillHead" in fixed_payload and isinstance(fixed_payload["FBillHead"], dict):
            bill_head = fixed_payload["FBillHead"]
            for key in list(bill_head.keys()):
                if key in self.fields:
                    continue
                corrected = self.find_similar_field(key, head_fields)
                if corrected:
                    bill_head[corrected] = bill_head.pop(key)
                    _record(f"FBillHead.{key}", f"FBillHead.{corrected}", "FBillHead")
                else:
                    unknown.append({
                        "field": f"FBillHead.{key}",
                        "location": "FBillHead",
                        "suggestion": (
                            f"「{key}」不是 {self.form_id} 的有效字段，且未能自动匹配。"
                            f"请调用 kingdee_get_fields 查该单据的真实字段名后重试。"
                        ),
                    })

        # 3. 修正分录内的字段（候选集限定为该分录子字段，避免误匹配到顶层字段）
        for entry_name, entry_def in self.fields.items():
            if entry_def.is_entry and entry_name in fixed_payload:
                valid_entry_fields = set(c.name for c in entry_def.children)
                if isinstance(fixed_payload[entry_name], list):
                    for idx, entry in enumerate(fixed_payload[entry_name]):
                        if isinstance(entry, dict):
                            for key in list(entry.keys()):
                                if key in valid_entry_fields:
                                    continue
                                corrected = self.find_similar_field(key, list(valid_entry_fields))
                                if corrected:
                                    entry[corrected] = entry.pop(key)
                                    _record(f"{entry_name}[{idx}].{key}", f"{entry_name}[{idx}].{corrected}", entry_name)
                                else:
                                    unknown.append({
                                        "field": f"{entry_name}[{idx}].{key}",
                                        "location": entry_name,
                                        "suggestion": (
                                            f"「{key}」不是 {entry_name} 的有效字段，且未能自动匹配。"
                                            f"请调用 kingdee_get_fields 查该单据的真实字段名后重试。"
                                        ),
                                    })

        return fixed_payload, fixes, unknown


def _metadata_cache_dir() -> str:
    """元数据磁盘缓存目录（可用 KINGDEE_METADATA_CACHE_DIR 覆盖）"""
    d = os.environ.get(
        "KINGDEE_METADATA_CACHE_DIR",
        os.path.join(os.path.expanduser("~"), ".workbuddy", "kingdee_metadata_cache"),
    )
    os.makedirs(d, exist_ok=True)
    return d


def _metadata_cache_path(form_id: str) -> str:
    """按环境(服务地址)+表单 生成缓存文件路径，避免多环境串缓存"""
    base = _env_cfg("SERVER_URL", "unknown").rstrip("/") or "unknown"
    env_hash = hashlib.md5(base.encode("utf-8")).hexdigest()[:8]
    return os.path.join(_metadata_cache_dir(), f"{env_hash}_{form_id}.json")


async def _query_metadata(form_id: str, force: bool = False) -> Optional[dict]:
    """
    查询表单元数据（内存缓存 + 磁盘缓存，避免每次重查最慢的 QueryBusinessInfo）

    Args:
        force: True 时忽略缓存、强制重新从金蝶拉取（用于元数据变更后刷新）

    Returns:
        元数据字典，失败返回 None
    """
    global _METADATA_CACHE, _session_id

    # 1. 内存缓存
    if not force and form_id in _METADATA_CACHE:
        return _METADATA_CACHE[form_id]

    # 2. 磁盘缓存
    if not force:
        path = _metadata_cache_path(form_id)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                _METADATA_CACHE[form_id] = data
                return data
            except Exception:
                pass

    try:
        body = json.dumps({"FormId": form_id}, ensure_ascii=False)

        async def _do_post(session: str, client: httpx.AsyncClient) -> httpx.Response:
            # 金蝶 WebAPI 统一使用 form-urlencoded + data 字段（JSON 字符串）
            return await client.post(
                _url("metadata"),
                data={"data": body},
                headers={
                    "Cookie": f"kdservice-sessionid={session}",
                },
            )

        async with httpx.AsyncClient(timeout=30, proxy=None,
                                      transport=httpx.AsyncHTTPTransport(http1=True)) as client:
            if not _session_id:
                await _login()

            resp = await _do_post(_session_id, client)

            # session 过期则重新登录重试一次
            if _is_session_expired(resp):
                await _login()
                resp = await _do_post(_session_id, client)

            resp.raise_for_status()
            result = resp.json()

            # 写入内存 + 磁盘缓存
            _METADATA_CACHE[form_id] = result
            try:
                with open(_metadata_cache_path(form_id), "w", encoding="utf-8") as f:
                    json.dump(result, f, ensure_ascii=False)
            except Exception:
                pass
            return result
    except Exception:
        return None


async def _get_metadata_validator(form_id: str, force: bool = False) -> Optional[MetadataValidator]:
    """获取元数据验证器（带缓存）"""
    # 先检查内存缓存（强制刷新时跳过）
    if not force:
        validator = MetadataValidator.get(form_id)
        if validator:
            return validator

    # 获取元数据
    metadata = await _query_metadata(form_id, force=force)
    if not metadata:
        return None

    # 创建验证器并缓存
    validator = MetadataValidator(metadata, form_id=form_id)
    MetadataValidator.set(form_id, validator)
    return validator


# 💡 REMEMBER: 元数据自动纠错 - 使用 QueryBusinessInfo 验证和修正字段名

# ─────────────────────────────────────────────
# 常用表单目录（form_id 映射）
# 字段说明：
#   name       — 表单中文名称
#   alias      — 常用别名列表（用于 AI 理解用户意图）
#   desc       — 表单用途描述（帮助 AI 判断何时使用该表单）
#   fields     — 推荐查询字段（逗号分隔，*标记字段在某些环境可能不可用）
#   business_rules — 关键业务规则（字段→含义 / 操作限制）
#   db_tables  — 对应数据库表名（主表 + 分录表）
#
# 环境说明：
#   字段标注 [需启用供应链] 表示需要采购/库存模块启用后才存在
#   业务规则字段（如 FLinkQty/FBusinessClose）在 demo 环境可能不存在
#   💡 REMEMBER: demo 环境缺失字段：FLinkQty, FBusinessClose, FFreezeStatus, FTerminateStatus, FDlyCntl_Low/High, FCloseStatus, FTotalAmount
#   如遇字段不存在错误，请用 kingdee_get_fields(form_id) 查看实际可用字段
# ─────────────────────────────────────────────

FORM_CATALOG = {
    # ══════════════════════════════════════════════════════
    # 基础资料
    # ══════════════════════════════════════════════════════
    "BD_Material": {
        "name": "物料",
        "alias": ["物料", "材料", "商品", "产品"],
        "desc": "企业采购、生产、销售的最小存货单位，是供应链和财务核算的基础。",
        "fields": "FMaterialId,FNumber,FName,FSpecification,FUnitID.FName,FMaterialGroup.FName,FDocumentStatus",
        "db_tables": ("T_BD_MATERIAL", "T_BD_MATERIALENTRY"),
    },
    "BD_Customer": {
        "name": "客户",
        "alias": ["客户", "客户档案", "客户资料"],
        "desc": "企业销售业务中的购买方（下游）。",
        "fields": "FNumber,FName,FShortName,FContact,FPhone,FDocumentStatus",
        "db_tables": ("T_BD_CUSTOMER",),
    },
    "BD_Supplier": {
        "name": "供应商",
        "alias": ["供应商", "供应商档案", "厂家", "供货商"],
        "desc": "企业采购业务中的供应方（上游）。",
        "fields": "FSupplierId,FNumber,FName,FShortName,FContact,FPhone,FDocumentStatus",
        "db_tables": ("T_BD_SUPPLIER",),
    },
    "BD_Department": {
        "name": "部门",
        "alias": ["部门", "组织", "组织架构"],
        "desc": "企业内部组织单元，用于业务归属和权限控制。",
        "fields": "FDeptId,FNumber,FName,FFullName,FParentID.FName",
        "db_tables": ("T_BD_DEPARTMENT",),
    },
    "BD_Empinfo": {
        "name": "员工",
        "alias": ["员工", "人员", "职员", "用户", "采购员"],
        "desc": "企业职员资料，常用于采购员、销售员等业务角色指定。",
        "fields": "FID,FStaffNumber,FName,FDeptId.FName,FDocumentStatus",
        "db_tables": ("T_BD_EMPINFO",),
    },
    "BD_Stock": {
        "name": "仓库",
        "alias": ["仓库", "库房", "仓位", "库存组织"],
        "desc": "物料存储位置，是出入库和库存管理的核心维度。",
        "fields": "FStockId,FNumber,FName,FGroup.FName,FStockType.FName,FDocumentStatus",
        "db_tables": ("T_BD_STOCK",),
    },
    "BD_Unit": {
        "name": "计量单位",
        "alias": ["单位", "计量单位", "单位组"],
        "desc": "物料数量的计量标准，如个、件、箱、吨等。",
        "fields": "FUnitId,FNumber,FName,FType",
        "db_tables": ("T_BD_UNIT",),
    },
    "BD_Currency": {
        "name": "币别",
        "alias": ["币别", "货币", "币种"],
        "desc": "业务交易的货币类型，如人民币、美元等。",
        "fields": "FCurrencyId,FNumber,FName,FSymbol,FExchangeRateType",
        "db_tables": ("T_BD_CURRENCY",),
    },

    # ══════════════════════════════════════════════════════
    # 供应链：采购
    # ══════════════════════════════════════════════════════

    "PUR_PurchaseOrder": {
        "name": "采购订单",
        "alias": ["采购订单", "采购单", "PO", "采购合同订单"],
        "desc": (
            "企业与供应商的采购协议，记录货物规格、价格、交货条件，是采购业务的核心单据。"
            "与收料通知单、采购入库单、退料申请单有上下游关联关系。"
        ),
        # 注：FTotalAmount/FLinkQty/FBusinessClose 等字段在 demo 环境可能不存在，
        #     如遇字段不存在错误，请用 kingdee_get_fields 确认实际可用字段
        "fields": (
            "FID,FBillNo,FDate,FDocumentStatus,"
            "FSupplierId.FName,FSupplierId.FNumber,"
            "FPurchaseDeptId.FName,FPurchaserId.FName,"
            "FTaxAmount,FAllAmount,"
            "FMaterialId.FName,FMaterialId.FNumber,FQty,"
            "FReceiveQty,FStockInQty"
        ),
        "db_tables": ("T_PUR_POORDER", "T_PUR_POORDERENTRY"),
        "business_rules": {
            "FReceiveQty": "累计收料数量（收料单审核时累加，反审核时扣减）",
            "FStockInQty": "累计入库数量（入库单审核时累加，反审核时扣减）",
            "FLinkQty [需启用供应链]": "关联数量 = 累计收料数量 + 累计入库数量，>=订单数量时无法下推",
            "FBusinessClose [需启用供应链]": "业务关闭状态（A=正常 B=业务关闭）",
            "FFreezeStatus [需启用供应链]": "冻结状态（A=正常 B=冻结）",
            "FTerminateStatus [需启用供应链]": "终止状态（A=正常 B=终止）",
            "FDlyCntl_Low [需启用供应链]": "交货下限，勾选控制交货数量后生效",
            "FDlyCntl_High [需启用供应链]": "交货上限，勾选控制交货数量后生效",
            "FCloseStatus [需启用供应链]": "整单关闭状态（A=未关闭 B=已关闭）",
            "下推收料通知单": "单据状态=已审核 + 关闭状态=未关闭 + 业务状态=正常 + 关联数量<订单数量",
            "下推采购入库单": "单据状态=已审核 + 关闭状态=未关闭 + 业务状态=正常 + 关联数量<订单数量 + 来料检验=未勾选",
            "交货数量控制 [需启用供应链]": "勾选后：关联数量>=交货下限无法下推；关联数量+本次>交货上限目标单据无法保存",
            "业务关闭条件 [需启用供应链]": "累计入库数量>=交货下限时，该行自动业务关闭；<交货下限自动反关闭",
            "冻结/终止限制 [需启用供应链]": "冻结或终止的分录行只允许查看、反冻结/反终止、打印、引入引出",
            "预付关联": "采购订单被付款单关联后，不可反审核",
        },
    },

    "PUR_ReceiveBill": {
        "name": "收料通知单",
        "alias": ["收料通知", "到货通知", "收料单", "来料通知"],
        "desc": (
            "供应商发货到货后创建的通知单，用于来料检验和入库准备。"
            "可直接下推采购入库单；若物料勾选来料检验，则入库必须经由收料单。"
        ),
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FStockOrgId.FName,FInspectStatus",
        "db_tables": ("T_PUR_RECEIVEBILL", "T_PUR_RECEIVEBILLENTRY"),
        "business_rules": {
            "来料检验": "物料勾选来料检验时，入库必须先收料再检验，无法直接从订单下推入库单",
            "审核更新": "收料单审核时，累加采购订单【累计收料数量】；反审核时扣减",
            "下推入库": "可下推采购入库单；下推时入库单日期须在最早/最晚交货时间内",
        },
    },

    "PUR_MRB": {
        "name": "采购退料单",
        "alias": ["采购退料", "退货单", "来料不良退货"],
        "desc": "供应商供货存在质量问题时，向供应商退货的单据。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FReturnReason,FReturnQty",
        "db_tables": ("T_PUR_MRB", "T_PUR_MRBENTRY"),
        "business_rules": {
            "退料前提": "采购订单【检验可退数量】或【库存可退数量】>0 时才可发起退料",
            "补料方式": "与采购订单关联的退料单【补料方式】必须为按原单补料",
        },
    },

    "PUR_Requisition": {
        "name": "采购申请单",
        "alias": ["采购申请", "申购单", "请购单", "采购需求"],
        "desc": (
            "企业内部各需求部门发起的采购需求，是采购流程的起点。"
            "可下推生成采购订单、采购询价单等。审核后流转至采购部门执行。"
        ),
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FApplicantId.FName,FRequestDeptId.FName,FApplicantDeptId.FName,FTotalAmount",
        "db_tables": ("T_PUR_REQUISITION", "T_PUR_REQUISITIONENTRY"),
        "business_rules": {
            "流转方向": "采购申请单 → 采购订单 或 采购询价单（RFQ）",
            "单人审核": "同一采购员同一天只能审核一张采购申请单",
        },
    },

    "PUR_MRAPP": {
        "name": "退料申请单",
        "alias": ["退料申请", "退料申请单"],
        "desc": "库存物料需要退还给供应商时，发起的退料申请。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FReturnType,FReturnQty",
        "db_tables": ("T_PUR_MRAPP", "T_PUR_MRAPPDISENTRY"),
    },

    "PUR_Contract": {
        "name": "采购合同",
        "alias": ["采购合同", "合同", "采购协议"],
        "desc": "与供应商签订的框架采购协议，可关联具体采购订单执行。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FTotalAmount,FContractStatus",
        "db_tables": ("T_PUR_CONTRACT",),
    },

    "PUR_PriceCategory": {
        "name": "采购价目表",
        "alias": ["采购价目", "采购价格", "价格资料", "供应商价格"],
        "desc": "供应商对特定物料的定价清单，采购订单可直接引用价目表价格。",
        "fields": "FID,FBillNo,FDocumentStatus,FSupplierId.FName,FMaterialId.FName,FPrice,FTaxPrice,FCurrencyId.FName",
        "db_tables": ("T_PUR_PRICECATEGORY", "T_PUR_PRICECATEGORYENTRY"),
    },

    "PUR_PAT": {
        "name": "采购调价表",
        "alias": ["采购调价", "调价表", "价格调整"],
        "desc": "调整采购价目表中物料价格的单据，有生效日期控制。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FMaterialId.FName,FOldPrice,FNewPrice,FEffectiveDate",
        "db_tables": ("T_PUR_PAT", "T_PUR_PATENTRY"),
    },

    # ══════════════════════════════════════════════════════
    # 供应链：供应商协同
    # ══════════════════════════════════════════════════════

    "SVM_InquiryBill": {
        "name": "采购询价单",
        "alias": ["询价单", "询价", "RFQ", "请求报价"],
        "desc": "向供应商发起采购询价（Request for Quotation），收集报价信息。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FExpiryDate",
        "db_tables": ("T_SVM_INQUIRYBILL", "T_SVM_INQUIRYBILLENTRY"),
    },

    "SVM_QuoteBill": {
        "name": "供应商报价单",
        "alias": ["报价单", "报价", "供应商报价", "报价响应"],
        "desc": "供应商对询价单的响应，包含物料价格、货期等信息。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FMaterialId.FName,FPrice,FQuantity,FDeliveryDate",
        "db_tables": ("T_SVM_QUOTEBILL", "T_SVM_QUOTEBILLENTRY"),
    },

    "SVM_ComparePrice": {
        "name": "比价单",
        "alias": ["比价", "比价单", "价格比较"],
        "desc": "对多个供应商报价进行比价分析，辅助采购决策。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FMaterialId.FName,FSupplierId.FName,FPrice,FBestSupplier",
        "db_tables": ("T_SVM_COMPAREPRICE",),
    },

    # ══════════════════════════════════════════════════════
    # 供应链：销售
    # ══════════════════════════════════════════════════════

    "SAL_SaleOrder": {
        "name": "销售订单",
        "alias": ["销售订单", "销售单", "SO", "销售合同"],
        "desc": (
            "企业与客户的销售协议，记录销售货物、价格、交货条件。"
            "可下推生成销售出库单、销售退货单、发货通知单等。"
        ),
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FCustId.FName,FSalesOrgId.FName,FSalesManId.FName,FTotalAmount,FLinkQty,FStockOutQty,FDeliQty",
        "db_tables": ("T_SAL_SALEORDER", "T_SAL_SALEORDERENTRY"),
        "business_rules": {
            "FLinkQty": "关联数量 = 已出库数量 + 已关联数量",
            "FStockOutQty": "累计出库数量（销售出库单审核时累加）",
            "FDeliQty": "累计发货数量",
            "关闭条件": "累计出库数量 >= 订单数量时自动行关闭",
            "冻结/终止": "冻结或终止的分录行不允许编辑和关联操作",
        },
    },

    "SAL_OUTSTOCK": {
        "name": "销售出库单",
        "alias": ["销售出库", "出货单", "发货单", "销售发货"],
        "desc": (
            "销售订单下推或手工创建的发货单据，确认货物出库并更新库存。"
            "审核时自动更新销售订单的累计出库数量。"
        ),
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FCustId.FName,FStockOrgId.FName,FStockId.FName,FOutQty",
        "db_tables": ("T_SAL_OUTSTOCK", "T_SAL_OUTSTOCKENTRY"),
        "business_rules": {
            "审核更新": "审核时累加销售订单【累计出库数量】；反审核时扣减",
            "可发量控制": "可发量不足时无法出库（勾选控制可发量时）",
        },
    },

    "SAL_RETURNSTOCK": {
        "name": "销售退货单",
        "alias": ["销售退货", "退货", "客户退货"],
        "desc": "客户因质量问题等原因退货的单据，审核时更新原销售订单的退货数量。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FCustId.FName,FReturnReason,FReturnQty",
        "db_tables": ("T_SAL_RETURNSTOCK", "T_SAL_RETURNSTOCKENTRY"),
    },

    "SAL_Quotation": {
        "name": "销售报价单",
        "alias": ["销售报价", "报价单", "SQ", "销售提案"],
        "desc": "向客户提供的商品或服务价格方案，可作为销售订单的参考价格。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FCustId.FName,FSalesmanId.FName,FTotalAmount,FExpiryDate",
        "db_tables": ("T_SAL_QUOTATION", "T_SAL_QUOTATIONENTRY"),
    },

    "SAL_DELIVERYNOTICE": {
        "name": "发货通知单",
        "alias": ["发货通知", "送货通知", "发货单"],
        "desc": "销售出库前的发货准备单据，可下推生成销售出库单。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FCustId.FName,FDeliveryDate,FNoticeQty",
        "db_tables": ("T_SAL_DELIVERYNOTICE", "T_SAL_DELIVERYNOTICEENTRY"),
    },

    "SAL_RetuenNotice": {
        "name": "退货通知单",
        "alias": ["退货通知", "退货单", "客户退货通知"],
        "desc": "客户退货时的通知单，可下推生成销售退货单。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FCustId.FName,FReturnReason,FReturnQty",
        "db_tables": ("T_SAL_RETURNNOTICE", "T_SAL_RETURNNOTICEENTRY"),
    },

    "SAL_AvailableQuery": {
        "name": "可发量查询",
        "alias": ["可发量", "可用量", "可用库存", "库存可用量"],
        "desc": "查询物料在指定仓库的可用库存数量（可发量 = 即时库存 - 已分配量）。",
        "fields": "FMaterialId.FNumber,FMaterialId.FName,FStockId.FName,FAvailableQty,FUnitId.FName",
        "db_tables": ("V_SAL_AVAILABLEQTY",),
    },

    # ══════════════════════════════════════════════════════
    # 供应链：库存
    # ══════════════════════════════════════════════════════

    "STK_InStock": {
        "name": "采购入库单",
        "alias": ["采购入库", "入库单", "入库", "来货入库"],
        "desc": (
            "物料实际验收入库的单据。来料检验的物料须先收料检验，合格后再入库；"
            "不需检验的物料可直接从采购订单下推入库。"
            "审核时累加采购订单【累计入库数量】。"
        ),
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FStockOrgId.FName,FStockId.FName,FMaterialId.FName,FInQty,FSupplierId.FName",
        "db_tables": ("T_STK_INSTOCK", "T_STK_INSTOCKENTRY"),
        "business_rules": {
            "审核更新": "入库单审核时累加采购订单【累计入库数量】；反审核时扣减",
            "交货数量控制": "勾选控制交货数量时，入库数量不能超过采购订单【交货上限】",
            "交货时间控制": "入库日期须在采购订单【最早/最晚交货时间】之间",
        },
    },

    "STK_MisDelivery": {
        "name": "其他出库单",
        "alias": ["其他出库", "杂发", "领料", "生产领料"],
        "desc": "除销售出库外的物料出库单据，如生产领料、样品领用等。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FStockOrgId.FName,FStockId.FName,FOutQty,FReason",
        "db_tables": ("T_STK_MISDELIVERY", "T_STK_MISDELIVERYENTRY"),
    },

    "STK_Miscellaneous": {
        "name": "其他入库单",
        "alias": ["其他入库", "杂收", "盘盈入库"],
        "desc": "除采购入库外的物料入库单据，如盘盈入库、样品入库等。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FStockOrgId.FName,FStockId.FName,FInQty,FReason",
        "db_tables": ("T_STK_MISCELLANEOUS", "T_STK_MISCELLANEOUSENTRY"),
    },

    "STK_TransferDirect": {
        "name": "直接调拨单",
        "alias": ["调拨", "调拨单", "库存调拨", "仓库调拨"],
        "desc": "仓库之间的物料调拨，单据审核后直接更新即时库存。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FStockOutId.FName,FStockInId.FName,FMaterialId.FName,FTransferQty",
        "db_tables": ("T_STK_TRANSFERDIRECT", "T_STK_TRANSFERDIRECTENTRY"),
    },

    "STK_Inventory": {
        "name": "即时库存",
        "alias": ["库存", "即时库存", "库存查询", "现存量"],
        "desc": "物料在各仓库的实时库存数量，是出入库业务的结果。",
        "fields": "FMaterialId.FNumber,FMaterialId.FName,FStockId.FName,FStockLocId.FName,FBaseQty,FUnitId.FName",
        "db_tables": ("T_STK_INVENTORY",),
        "business_rules": {
            "库存冻结": "冻结的库存行不允许出库",
            "批次管理": "有批号的物料出库须指定批号",
        },
    },

    "STK_StockCountInput": {
        "name": "盘点单",
        "alias": ["盘点", "盘点单", "库存盘点", "盘点"],
        "desc": "定期或不定期对仓库物料进行清点，差异生成其他出入库单据。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FStockId.FName,FInspectorId.FName,FStockTakeStatus",
        "db_tables": ("T_STK_STKCOUNTINPUT", "T_STK_STKCOUNTINPUTENTRY"),
    },

    "STK_TransferApply": {
        "name": "调拨申请单",
        "alias": ["调拨申请", "调拨单申请"],
        "desc": "申请仓库之间物料调拨，审核后下推生成调拨单。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FSendStockId.FName,FReceiveStockId.FName,FMaterialId.FName,FApplyQty",
        "db_tables": ("T_STK_TRANSFERAPPLY", "T_STK_TRANSFERAPPLYENTRY"),
    },

    "STK_TRANSFERIN": {
        "name": "分布式调入单",
        "alias": ["调入单", "调拨入库", "调拨接收"],
        "desc": "分布式调拨模式下的调入单，由调出单下推生成。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FStockOrgId.FName,FStockId.FName,FInQty",
        "db_tables": ("T_STK_TRANSFERIN", "T_STK_TRANSFERINENTRY"),
    },

    "STK_TRANSFEROUT": {
        "name": "分布式调出单",
        "alias": ["调出单", "调拨出库", "调拨发出"],
        "desc": "分布式调拨模式下的调出单，审核后下推生成调入单。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FStockOrgId.FName,FStockId.FName,FOutQty",
        "db_tables": ("T_STK_TRANSFEROUT", "T_STK_TRANSFEROUTENTRY"),
    },

    "STK_AssembledApp": {
        "name": "组装拆卸单",
        "alias": ["组装", "拆卸", "组装拆卸", "拆装"],
        "desc": "将多个物料组装为产成品，或将产成品拆卸为原材料。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FStockId.FName,FAssembleType,FMaterialId.FName",
        "db_tables": ("T_STK_ASSEMBLEAPP", "T_STK_ASSEMBLEAPPENTRY"),
    },

    "STK_OutStockApply": {
        "name": "出库申请单",
        "alias": ["出库申请", "领料申请"],
        "desc": "物料需要出库时发起的申请，如生产领料申请。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FStockOrgId.FName,FMaterialId.FName,FApplyQty",
        "db_tables": ("T_STK_OUTSTOCKAPPLY", "T_STK_OUTSTOCKAPPLYENTRY"),
    },

    "STK_StatusConvert": {
        "name": "形态转换单",
        "alias": ["形态转换", "库存状态", "状态转换"],
        "desc": "物料在仓库内的状态变更（如合格品→不良品），仅更新库存状态不移动数量。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FStockId.FName,FMaterialId.FName,FStatusBefore,FStatusAfter,FConvertQty",
        "db_tables": ("T_STK_STATUSCONVERT", "T_STK_STATUSCONVERTENTRY"),
    },

    # ══════════════════════════════════════════════════════
    # 供应链：质量
    # ══════════════════════════════════════════════════════

    "QIS_InspectBill": {
        "name": "来料检验单",
        "alias": ["来料检验", "质检单", "质量检验", "IQC", "来料质检"],
        "desc": (
            "对采购物料进行质量检验，判断是否允许入库。"
            "来料检验单须关联收料通知单生成；检验结果决定物料入合格品还是不良品库。"
        ),
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FMaterialId.FName,FPassQty,FFailQty,FInspectResult",
        "db_tables": ("T_QIS_INSPECTBILL", "T_QIS_INSPECTBILLENTRY"),
        "business_rules": {
            "检验结果": "FPassQty=合格数量，FFailQty=不合格数量",
            "合格品入库": "合格物料下推入库单至合格品仓库",
            "不合格处理": "不合格物料需走特采或退货流程",
        },
    },

    # ══════════════════════════════════════════════════════
    # 财务
    # ══════════════════════════════════════════════════════

    "AP_Payable": {
        "name": "应付单",
        "alias": ["应付", "应付单", "应付账款", "采购发票"],
        "desc": "记录企业对供应商的应付账款，由采购入库单下推或手工创建。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FAmount,FCloseStatus",
        "db_tables": ("T_AP_PAYABLE", "T_AP_PAYABLEENTRY"),
        "business_rules": {
            "核销": "付款单核销后，采购订单的预付金额会被占用",
            "付款关联": "采购订单被付款单关联后，不可反审核",
        },
    },

    "AR_Receivable": {
        "name": "应收单/收款单",
        "alias": ["应收", "应收单", "收款单", "回款", "应收账款", "营收", "现金回款", "票据回款"],
        "desc": "记录客户应收账款，包含应收金额、已核销金额和核销状态。"
                "是营收、回款、应收余额等财务指标的核心数据来源。"
                "注：不同金蝶账套字段名可能不同（如 FCUSTOMERID vs FCustId），"
                "先调用 kingdee_get_fields 确认可用字段。",
        "fields": (
            "FID,FBillNo,FDATE,FDocumentStatus,"
            "FCUSTOMERID.FName,FCUSTOMERID.FNumber,"
            "FALLAMOUNTFOR,FNOTAXAMOUNTFOR,FRELATEHADPAYAMOUNT,"
            "FWRITTENOFFSTATUS,FOPENSTATUS,FENDDATE_H,"
            "FSETTLEORGID.FName,FISINIT"
        ),
        "db_tables": ("T_AR_RECEIVABLE", "T_AR_RECEIVABLEENTRY"),
        "common_filters": [
            "FDocumentStatus='C'                           # 已审核",
            "FDATE>='2026-01-01' and FDATE<='2026-01-31'  # 指定月份",
            "FWRITTENOFFSTATUS='A'                         # 未核销",
            "FOPENSTATUS='A'                               # 未关闭",
            "FISINIT=false                                 # 业务单据（排除期初）",
        ],
    },

    "GL_VOUCHER": {
        "name": "凭证",
        "alias": ["凭证", "记账凭证", "总账凭证", "会计凭证", "凭证管理"],
        "desc": "总账记账凭证。注意：新增请用专用工具 kingdee_create_voucher（确定性生成、自动处理借贷平衡和维度 FDetailID），不要用通用 save_bill 手写分录。字段名为元数据 Key（FDEBIT/FCREDIT/FDC），分录节点 FEntity。",
        "fields": "FBillNo,FDate,FDocumentStatus,FVOUCHERGROUPID,FVOUCHERGROUPNO,FAccountBookID",
        "db_tables": ("T_GL_VOUCHER", "T_GL_VOUCHERENTRY"),
        "business_rules": {
            "新增首选": "用 kingdee_create_voucher，勿直接 save_bill 手写凭证分录",
            "查询注意": "凭证元数据无 FID 字段，通用 query_bills 勿指定 FID；单号用 FBillNo",
            "必填": "FAccountBookID,FDate,FVOUCHERGROUPID,FVOUCHERGROUPNO,FDocumentStatus 等；期间须为打开期间",
        },
    },

    "AR_RECEIVEBILL": {
        "name": "收款单（标准）",
        "alias": ["收款单", "标准收款单", "收款", "客户收款"],
        "desc": "金蝶标准收款单（出纳管理）。注意：你们环境另有二开收款单 TRNV_Receipt，走 kingdee_create_lx_billing 一站式工具；本条目是标准单。标准收款单与应收票据共用物理表 T_AR_RECEIVEBILL。",
        "fields": "FID,FBillNo,FDATE,FDOCUMENTSTATUS,FCURRENCYID,FSETTLEORGID,FCancelStatus,FBillTypeID,FCONTACTUNIT,FCONTACTUNITTYPE,FPAYORGID",
        "db_tables": ("T_AR_RECEIVEBILL", "T_AR_RECEIVEBILLENTRY"),
        "business_rules": {
            "与二开区分": "二开收款单用 TRNV_Receipt + kingdee_create_lx_billing；标准收款单才用本 FormId",
            "必填": "FDATE,FCURRENCYID,FBillTypeID,FCONTACTUNIT,FCONTACTUNITTYPE,FPAYUNIT,FPAYUNITTYPE,FBUSINESSTYPE,FPAYORGID 等",
        },
    },

    "AP_PAYBILL": {
        "name": "付款单（标准）",
        "alias": ["付款单", "标准付款单", "付款", "供应商付款"],
        "desc": "金蝶标准付款单（出纳管理）。注意：你们环境另有二开付款单 TRNV_PaymentSlip，走 kingdee_create_lx_billing 一站式工具；本条目是标准单。",
        "fields": "FID,FBillNo,FDATE,FDOCUMENTSTATUS,FCURRENCYID,FSETTLEORGID,FCancelStatus,FBillTypeID,FCONTACTUNIT,FCONTACTUNITTYPE,FPAYORGID",
        "db_tables": ("T_AP_PAYBILL", "T_AP_PAYBILLENTRY"),
        "business_rules": {
            "与二开区分": "二开付款单用 TRNV_PaymentSlip + kingdee_create_lx_billing；标准付款单才用本 FormId",
            "必填": "FDATE,FCURRENCYID,FBillTypeID,FCONTACTUNIT,FCONTACTUNITTYPE,FRECTUNIT,FRECTUNITTYPE,FBUSINESSTYPE,FPAYORGID 等",
        },
    },

    # ── 财务：应收应付/出纳/票据（2026-12-07 本机账套实测 FormId）──

    "AR_OtherRecAble": {
        "name": "其他应收单",
        "alias": ["其他应收", "其他应收单", "其他应收账款", "其他应收款"],
        "desc": "记录非主营业务产生的应收款项（如员工借款、押金、代垫费用等）。注意 FormId 金蝶官方拼写为 AR_OtherRecAble（非 AR_OtherRecivable）。",
        "fields": "FID,FBillNo,FDATE,FDocumentStatus,FCONTACTUNIT,FCONTACTUNITTYPE,FAMOUNT,FAMOUNTFOR,FCURRENCYID,FSETTLEORGID,FBillTypeID",
        "db_tables": ("T_AR_OtherRecAble", "T_AR_OtherRecAbleENTRY"),
        "business_rules": {
            "字段命名": "QueryBusinessInfo 返回全大写物理字段名（FAMOUNT/FDATE），WebAPI 查询大小写均可",
            "必填": "FBillTypeID,FDATE,FCONTACTUNIT,FCONTACTUNITTYPE,FCURRENCYID,FSETTLEORGID 等",
        },
    },

    "AP_OtherPayable": {
        "name": "其他应付单",
        "alias": ["其他应付", "其他应付单", "其他应付款", "其他应付账款"],
        "desc": "记录非采购业务产生的应付款项（如押金、代收代付款、员工垫付等）。",
        "fields": "FID,FBillNo,FDATE,FDocumentStatus,FCONTACTUNIT,FCONTACTUNITTYPE,FCURRENCYID,FSETTLEORGID,FBillTypeID",
        "db_tables": ("T_AP_OTHERPAYABLE", "T_AP_OTHERPAYABLEENTRY"),
        "business_rules": {
            "必填": "FBillTypeID,FDATE,FENDDATE_H,FCONTACTUNIT,FCONTACTUNITTYPE,FCURRENCYID,FSETTLEORGID 等",
        },
    },

    "CN_PayApply": {
        "name": "付款申请单",
        "alias": ["付款申请", "付款申请单", "付申请", "申请付款", "支付申请"],
        "desc": "向财务申请付款的单据，审核后下推付款单。注意 FormId 前缀是 CN（非 AP/AR）。",
        "fields": "FID,FBillNo,FDATE,FCONTACTUNIT,FCONTACTUNITTYPE,FAPPLYAMOUNT,FCURRENCYID,FSETTLEORGID,FBillTypeID",
        "db_tables": ("T_CN_PAYAPPLY", "T_CN_PAYAPPLYENTRY"),
        "business_rules": {
            "FormId提醒": "金蝶标准付款申请单 FormId = CN_PayApply，AP_PayApply/AR_PayApply 均不存在",
        },
    },

    "AR_RefundBill": {
        "name": "收款退款单",
        "alias": ["收款退款", "收款退款单", "退款单", "退款", "退客户款"],
        "desc": "已收款后需退还客户款项时使用的单据。",
        "fields": "FID,FBillNo,FDATE,FDocumentStatus,FCONTACTUNIT,FCONTACTUNITTYPE,FCURRENCYID,FSETTLEORGID,FBillTypeID",
        "db_tables": ("T_AR_REFUNDBILL", "T_AR_REFUNDBILLENTRY"),
    },

    "AR_ReceiveBill": {
        "name": "应收票据",
        "alias": ["应收票据", "票据", "银行承兑汇票", "商业承兑汇票", "收票"],
        "desc": "记录收到的商业汇票（银行承兑/商业承兑）。注意 FormId 为 AR_ReceiveBill（非 AR_BillReceive）。",
        "fields": "FID,FBillNo,FDATE,FDocumentStatus,FCONTACTUNIT,FCONTACTUNITTYPE,FCURRENCYID,FSETTLEORGID,FBillTypeID",
        "db_tables": ("T_AR_RECEIVEBILL", "T_AR_RECEIVEBILLENTRY"),
        "business_rules": {
            "FormId提醒": "金蝶应收票据 FormId = AR_ReceiveBill，AR_BillReceive/AR_NotesReceivable 均不存在",
        },
    },

    "AP_PayBill": {
        "name": "应付票据",
        "alias": ["应付票据", "付款票据", "开出票据", "付票"],
        "desc": "记录开出的商业汇票。注意 FormId 为 AP_PayBill（非 AP_BillPayable）。",
        "fields": "FID,FBillNo,FDATE,FDocumentStatus,FCONTACTUNIT,FCONTACTUNITTYPE,FCURRENCYID,FSETTLEORGID,FBillTypeID",
        "db_tables": ("T_AP_PAYBILL", "T_AP_PAYBILLENTRY"),
        "business_rules": {
            "FormId提醒": "金蝶应付票据 FormId = AP_PayBill，AP_BillPayable/AP_NotesPayable 均不存在",
        },
    },

    # ══════════════════════════════════════════════════════
    # 二开单据
    # ══════════════════════════════════════════════════════

    "TRNV_Receipt": {
        "name": "二开收款单",
        "alias": ["收款单", "二开收款", "SKD"],
        "desc": "二开定制的收款单（不走标准 AR_Receivable），支持从销售订单或销售订单收款计划下推生成。",
        "fields": "FID,FBillNo,FDocumentStatus,F_TRNV_BusinessDate",
        "db_tables": ("TRNV_t_Cust100002", "TRNV_t_Cust_Entry100007"),
        "entity_key": "FEntity",
        "entry_fields": {
            "TRNV_t_Cust_Entry100007": "FEntryID,F_TRNV_Amount_bh8,F_TRNV_SourceBillType_986,F_TRNV_SourceBillNo_0ev,F_TRNV_ReceiveType,F_TRNV_PONo,F_TRNV_Material,F_TRNV_Qty2,F_TRNV_OriginalPrice,F_TRNV_UnitPrice"
        },
        "business_rules": {
            "源单关联": "F_TRNV_SourceBillNo_0ev 存销售订单号(FBILLNO)；FEntity_Link.STableName ∈ {T_SAL_ORDERENTRY(按销售订单分录), T_SAL_ORDERPLAN(按销售订单收款计划)}",
            "金额字段": "明细收款金额 = F_TRNV_Amount_bh8",
            "已收汇总": "SUM(F_TRNV_Amount_bh8) WHERE FDOCUMENTSTATUS='C' GROUP BY F_TRNV_SourceBillNo_0ev",
            "反写约束": "不走标准 AR 链路，标准收款审核插件不监听本单；销售订单 FRECEIVEDAMOUNT 需自定义审核后插件反写",
            "字段命名": "金蝶 BOS WebAPI 字段名混合大小写（如 F_TRNV_Amount_bh8），不是全大写",
        },
    },

    "TRNV_PaymentSlip": {
        "name": "二开付款单",
        "alias": ["付款单", "二开付款", "FKD"],
        "desc": "二开定制的付款单（不走标准 AP_Payable），支持从采购订单或采购订单付款计划下推生成。F_TRNV_SONo 用于回挂对应销售订单做毛利闭环。",
        "fields": "FID,FBillNo,FDocumentStatus,F_TRNV_BusinessDate,F_TRNV_Base_hpu",
        "db_tables": ("TRNV_t_Cust100003", "TRNV_t_Cust_Entry100008"),
        "entity_key": "FEntity",
        "entry_fields": {
            "TRNV_t_Cust_Entry100008": "FEntryID,F_TRNV_Amount_bh8,F_TRNV_SourceBillType_986,F_TRNV_SourceBillNo_0ev,F_TRNV_PushDownType,F_TRNV_SONo,F_TRNV_Qty,F_TRNV_MaterialId,F_TRNV_OriginalPrice,F_TRNV_UnitPrice,F_TRNV_WaterBillNumber"
        },
        "business_rules": {
            "源单关联": "F_TRNV_SourceBillNo_0ev 存采购订单号；F_TRNV_SONo 冗余存关联销售订单号(用于毛利闭环对账)",
            "_LK 源表": "FEntity_Link.STableName ∈ {t_PUR_POOrderEntry(按订单分录下推), T_PUR_POORDERINSTALLMENT(按付款计划下推)}",
            "PushDownType": "1=按付款计划下推(对应 T_PUR_POORDERINSTALLMENT)；2/3=按订单分录下推(对应 t_PUR_POOrderEntry)",
            "金额字段": "明细付款金额 = F_TRNV_Amount_bh8",
            "反写约束": "不走标准 AP 链路；采购订单已付金额需自定义审核后插件反写",
            "毛利闭环": "同一笔销售：SUM(收款.F_TRNV_Amount_bh8 WHERE F_TRNV_SourceBillNo_0ev=SO号) - SUM(付款.F_TRNV_Amount_bh8 WHERE F_TRNV_SONo=SO号)",
            "字段命名": "金蝶 BOS WebAPI 字段名混合大小写（如 F_TRNV_Amount_bh8），不是全大写",
        },
    },

    # ══════════════════════════════════════════════════════
    # 委外加工
    # ══════════════════════════════════════════════════════

    "SUB_SubReqOrder": {
        "name": "委外加工订单",
        "alias": ["委外订单", "委外加工", "外协", "CP委外", "WIP", "在制", "委外在制"],
        "desc": (
            "外协生产任务单据，记录 CP 测试、封装、FT 成品测试等工序委托加工情况。"
            "FNoStockInQty 为当前未入库在制量，FPlanFinishDate 为计划完工日。"
            "FStatus 枚举：1=开工，3=完工，6=结案，7=结算。"
            "注：F_XTR_Qty 为晶圆辅单位片数（自定义扩展字段，非金蝶标准字段）。"
        ),
        "fields": (
            "FID,FBillNo,FDate,FDocumentStatus,FStatus,"
            "FSupplierId.FName,FSupplierId.FNumber,"
            "FTreeEntity_FEntryID,"
            "FMaterialId.FNumber,FMaterialId.FName,FMaterialId.FSpecification,"
            "FQty,FStockInQty,FNoStockInQty,"
            "FPlanFinishDate,FUnitId.FName,"
            "FLot.FNumber,FPurOrderNo"
        ),
        "db_tables": ("T_SUB_REQORDER", "T_SUB_REQORDERENTRY"),
        "common_filters": [
            "FDocumentStatus='C' and FStatus not in ('6','7')   # 已审核未结案（在制）",
            "FPlanFinishDate<GETDATE() and FStatus='1'           # 逾期开工中",
            "FStatus='3'                                         # 已完工待入库",
            "FSupplierId.FName like '%华力%'                     # 指定供应商",
        ],
    },

    # ══════════════════════════════════════════════════════
    # 生产
    # ══════════════════════════════════════════════════════

    # ── 生产制造：计划管理（2026-12-07 本机账套实测 FormId）──

    "PLN_Forecast": {
        "name": "预测单",
        "alias": ["预测单", "销售预测", "需求预测", "预测"],
        "desc": "记录未来物料需求预测，是 MRP 运算的重要需求来源之一。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FCancelStatus,FBillTypeID",
        "db_tables": ("T_PLN_FORECAST", "T_PLN_FORECASTENTRY"),
    },

    "PLN_ForecastChange": {
        "name": "预测单变更单",
        "alias": ["预测变更单", "预测单变更单", "预测变更", "预测调整单"],
        "desc": "对已生效预测单做新增/变更调整的单据（生产制造-计划管理-预测冲销）。⚠️本 FormId 依金蝶官方标准命名推定，本机 demo 账套未启用预测变更模块，View 接口探测 6 个候选名均返回『业务对象不存在』，故待验——首次使用前必须先调 kingdee_get_fields('PLN_ForecastChange') 确认，若报『业务对象不存在』说明该账套未启用此模块。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FChangeReason,FBillTypeID",
        "db_tables": ("T_PLN_FORECASTCHANGE", "T_PLN_FORECASTCHANGEENTRY"),
        "business_rules": {
            "待验": "FormId 未经真机确认，首次使用必须 get_fields 验证；与其他应收/付款申请等实测项不同",
            "关联": "变更类型含新增/变更两种；变更类需携带源预测单号",
        },
    },

    "PLN_PlanOrder": {
        "name": "计划订单",
        "alias": ["计划订单", "计划单", "MRP计划订单", "计划订单审核"],
        "desc": "MRP 运算后生成的计划订单建议，可下推生产订单/采购订单。字段含 FPlanStartDate/FPlanFinishDate 等。",
        "fields": "FID,FBillNo,FDocumentStatus,FSupplierId,FMaterialId,FPlanStartDate,FPlanFinishDate,FBillTypeID",
        "db_tables": ("T_PLN_PLANORDER", "T_PLN_PLBOMENTRY"),
        "business_rules": {
            "MRP关联": "计划订单由 MRP 运算产生；查询运算结果另见 kingdee_query_mrp_result（PLAN_MRPResult）",
            "必填": "FBillTypeID,FMaterialId,FPlanStartDate,FPlanFinishDate,FDemandOrgId,FSupplyOrgId 等",
        },
    },

    "PRD_MO": {
        "name": "生产订单",
        "alias": ["生产订单", "生产单", "MO", "工单", "工单生产"],
        "desc": (
            "生产部门依据生产计划下达的生产任务单，关联物料清单（BOM）和工艺路线。"
            "可下推生成生产领料单、产品入库单。"
        ),
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FMaterialId.FName,FUnitId.FName,FQty,FStockInQty,FPickMtrlQty,FPlanStartDate,FPlanFinishDate",
        "db_tables": ("T_PRD_MO", "T_PRD_MOENTRY"),
        "business_rules": {
            "FStockInQty": "累计产品入库数量（产品入库单审核时累加）",
            "FPickMtrlQty": "累计领料数量（生产领料单审核时累加）",
            "汇报投料": "生产汇报时投料数量累加至【累计投料数量】",
        },
    },

    "PRD_PickMtrl": {
        "name": "生产领料单",
        "alias": ["生产领料", "领料单", "领料"],
        "desc": "依据生产订单或工序汇报发起的领料单据，审核时扣减即时库存。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FMaterialId.FName,FStockId.FName,FPickQty,FMoBillNo",
        "db_tables": ("T_PRD_PICKMTRL", "T_PRD_PICKMTRLENTRY"),
        "business_rules": {
            "审核扣库": "审核时扣减即时库存；反审核时回补库存",
            "超领控制": "超领须经审批后才能继续领料",
        },
    },

    "PRD_Instock": {
        "name": "产品入库单",
        "alias": ["产品入库", "完工入库", "生产入库"],
        "desc": "生产完工的产品入库单据，审核时增加即时库存并更新生产订单。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FMaterialId.FName,FStockId.FName,FInQty,FMoBillNo",
        "db_tables": ("T_PRD_INSTOCK", "T_PRD_INSTOCKENTRY"),
    },

    # ══════════════════════════════════════════════════════
    # 费用报销
    # ══════════════════════════════════════════════════════

    "ER_ExpenseRequest": {
        "name": "费用申请单",
        "alias": ["费用申请", "申请单", "事前申请"],
        "desc": "业务发生前的事前费用申请，审核后可作为报销的依据。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FApplicantId.FName,FRequestDeptId.FName,FTotalAmount,FExpenseTypeId.FName",
        "db_tables": ("T_ER_EXPENSEREQUEST", "T_ER_EXPENSEREQUESTENTRY"),
    },

    "ER_ExpenseReimburse": {
        "name": "费用报销单",
        "alias": ["费用报销", "报销单", "报销", "事后报销"],
        "desc": "业务发生后的费用报销单据，可关联费用申请单，审核后生成付款单。",
        "fields": "FID,FBillNo,FDate,FDocumentStatus,FApplicantId.FName,FRequestDeptId.FName,FTotalReimAmount,FExpenseTypeId.FName",
        "db_tables": ("T_ER_EXPENSEREIMBURSE", "T_ER_EXPENSEREIMBURSEENTRY"),
        "business_rules": {
            "关联申请": "可关联费用申请单；无申请单的报销须走预算外审批流程",
            "审核后付款": "审核后可下推生成付款单",
        },
    },

    # ══════════════════════════════════════════════════════
    # 客户 6 大模块全量对象（2026-12-07，ApiDoc 详情接口权威 FormId）
    # 来源：/mscdp/apicenter/apiinfo/detail/{操作id} 的 data.formId
    # 共 145 对象；单据用通用 save/submit/audit，报表用 kingdee_query_report
    # ══════════════════════════════════════════════════════

    # ── 员工服务/人人报销（ApiDoc 权威 FormId，2026-12-07） ──
    "ER_ExpenseRequest_Travel": {
        "name": "出差申请单",
        "alias": ["出差申请单"],
        "desc": "人人报销-出差申请单（ApiDoc 权威 FormId=ER_ExpenseRequest_Travel）。类型：单据。",
        "fields": "FDate,FBillTypeID,FCancelStatus,FCloseStatus",
        "db_tables": ["T_ER_ExpenseRequest", "T_ER_ExpenseRequestEntry"],
        "business_rules": {"类型": "单据"},
    },
    "ER_ExpenseTransfer": {
        "name": "费用移转单",
        "alias": ["费用移转单"],
        "desc": "人人报销-费用移转单（ApiDoc 权威 FormId=ER_ExpenseTransfer）。类型：单据。",
        "fields": "FDate,FCONTACTUNIT,FBillTypeID,FCancelStatus",
        "db_tables": ["T_ER_ExpenseTransfer", "T_ER_ExpenseTransferEntry"],
        "business_rules": {"类型": "单据"},
    },
    "ER_ExpReimbursement": {
        "name": "费用报销单",
        "alias": ["费用报销单"],
        "desc": "人人报销-费用报销单（ApiDoc 权威 FormId=ER_ExpReimbursement）。类型：单据。",
        "fields": "FDate,FCONTACTUNIT,FBillTypeID,FCancelStatus",
        "db_tables": ["t_ER_ExpenseReimb", "t_ER_ExpenseReimbEntry"],
        "business_rules": {"类型": "单据"},
    },
    "ER_ExpReimbursement_Travel": {
        "name": "差旅费报销单",
        "alias": ["差旅费报销单"],
        "desc": "人人报销-差旅费报销单（ApiDoc 权威 FormId=ER_ExpReimbursement_Travel）。类型：单据。",
        "fields": "FDate,FCONTACTUNIT,FBillTypeID,FCancelStatus",
        "db_tables": ["t_ER_ExpenseReimb", "t_ER_ExpenseReimbEntry"],
        "business_rules": {"类型": "单据"},
    },
    "ER_HisBorrow": {
        "name": "历史借款余额",
        "alias": ["历史借款余额"],
        "desc": "人人报销-历史借款余额（ApiDoc 权威 FormId=ER_HisBorrow）。类型：单据。",
        "fields": "FCONTACTUNIT,FBillTypeID,FCancelStatus",
        "db_tables": ["T_ER_HISBORROW", "T_ER_HISBORROWENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "ER_LoanTransfer": {
        "name": "借款转移单",
        "alias": ["借款转移单"],
        "desc": "人人报销-借款转移单（ApiDoc 权威 FormId=ER_LoanTransfer）。类型：单据。",
        "fields": "FDate,FBillTypeID,FCancelStatus",
        "db_tables": ["T_ER_LOANTRANSFER", "T_ER_LOANTRANSFERENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "ER_ReasonsRequest": {
        "name": "事由申请单",
        "alias": ["事由申请单"],
        "desc": "人人报销-事由申请单（ApiDoc 权威 FormId=ER_ReasonsRequest）。类型：单据。",
        "fields": "FDate,FBillTypeID,FCancelStatus,FCloseStatus",
        "db_tables": ["t_ER_ReasonsRequest", "t_ER_ReasonsRequestEntry"],
        "business_rules": {"类型": "单据"},
    },

    # ── 财务会计/总账（ApiDoc 权威 FormId，2026-12-07） ──
    "BD_Account": {
        "name": "科目",
        "alias": ["科目"],
        "desc": "总账-科目（ApiDoc 权威 FormId=BD_Account）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_BD_ACCOUNT", "T_BD_ACCOUNTCY"],
        "business_rules": {"类型": "单据"},
    },
    "BD_AccountBook": {
        "name": "账簿",
        "alias": ["账簿"],
        "desc": "总账-账簿（ApiDoc 权威 FormId=BD_AccountBook）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_BD_ACCOUNTBOOK", "T_GL_ADJUSTPERIOD"],
        "business_rules": {"类型": "单据"},
    },
    "BD_Expense": {
        "name": "费用项目",
        "alias": ["费用项目"],
        "desc": "总账-费用项目（ApiDoc 权威 FormId=BD_Expense）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_BD_EXPENSE"],
        "business_rules": {"类型": "单据"},
    },
    "BD_Rate": {
        "name": "汇率",
        "alias": ["汇率"],
        "desc": "总账-汇率（ApiDoc 权威 FormId=BD_Rate）。类型：单据。",
        "fields": "FName",
        "db_tables": ["T_BD_Rate"],
        "business_rules": {"类型": "单据"},
    },
    "BD_SETTLETYPE": {
        "name": "结算方式",
        "alias": ["结算方式"],
        "desc": "总账-结算方式（ApiDoc 权威 FormId=BD_SETTLETYPE）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_BD_SETTLETYPE"],
        "business_rules": {"类型": "单据"},
    },
    "BD_VOUCHERGROUP": {
        "name": "凭证字",
        "alias": ["凭证字"],
        "desc": "总账-凭证字（ApiDoc 权威 FormId=BD_VOUCHERGROUP）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_BD_VOUCHERGROUP", "T_BD_VchGroupAcct"],
        "business_rules": {"类型": "单据"},
    },
    "GL_AgingSchedule": {
        "name": "总账账龄分析表",
        "alias": ["总账账龄分析表", "总账账龄分析"],
        "desc": "总账-总账账龄分析表（ApiDoc 权威 FormId=GL_AgingSchedule）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_CashFlow": {
        "name": "现金流量项目",
        "alias": ["现金流量项目"],
        "desc": "总账-现金流量项目（ApiDoc 权威 FormId=GL_CashFlow）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_GL_CASHFLOW"],
        "business_rules": {"类型": "单据"},
    },
    "GL_IMPORTCASHFLOW": {
        "name": "现金流量引入",
        "alias": ["现金流量引入"],
        "desc": "总账-现金流量引入（ApiDoc 权威 FormId=GL_IMPORTCASHFLOW）。类型：基础资料。基础资料对象，保存用 kingdee_save_bill，无提交/审核动作。",
        "fields": "FAMOUNT",
        "db_tables": ["T_GL_CFWEBAPI", "T_GL_CFWEBAPIENTRY"],
        "business_rules": {"类型": "基础资料"},
    },
    "GL_RPT_AccountBalance": {
        "name": "科目余额表",
        "alias": ["科目余额表", "科目余额"],
        "desc": "总账-科目余额表（ApiDoc 权威 FormId=GL_RPT_AccountBalance）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_RPT_AccountingItemsBalance": {
        "name": "核算维度余额表",
        "alias": ["核算维度余额表", "核算维度余额"],
        "desc": "总账-核算维度余额表（ApiDoc 权威 FormId=GL_RPT_AccountingItemsBalance）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_RPT_AllocateExchangeHistory": {
        "name": "多账簿调汇历史信息表",
        "alias": ["多账簿调汇历史信息表", "多账簿调汇历史信息"],
        "desc": "总账-多账簿调汇历史信息表（ApiDoc 权威 FormId=GL_RPT_AllocateExchangeHistory）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_Rpt_CashFlow": {
        "name": "现金流量表",
        "alias": ["现金流量表", "现金流量"],
        "desc": "总账-现金流量表（ApiDoc 权威 FormId=GL_Rpt_CashFlow）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_Rpt_CashflowQuery": {
        "name": "现金流量查询",
        "alias": ["现金流量查询", "现金流量查询"],
        "desc": "总账-现金流量查询（ApiDoc 权威 FormId=GL_Rpt_CashflowQuery）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_RPT_DailyReport": {
        "name": "日报表",
        "alias": ["日报表", "日报"],
        "desc": "总账-日报表（ApiDoc 权威 FormId=GL_RPT_DailyReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_RPT_GeneralLedger": {
        "name": "总分类账",
        "alias": ["总分类账", "总分类账"],
        "desc": "总账-总分类账（ApiDoc 权威 FormId=GL_RPT_GeneralLedger）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_RPT_MultFlexAccountDetail": {
        "name": "多账簿核算维度明细表",
        "alias": ["多账簿核算维度明细表", "多账簿核算维度明细"],
        "desc": "总账-多账簿核算维度明细表（ApiDoc 权威 FormId=GL_RPT_MultFlexAccountDetail）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_Rpt_MultiCashFlow": {
        "name": "多账簿现金流量表",
        "alias": ["多账簿现金流量表", "多账簿现金流量"],
        "desc": "总账-多账簿现金流量表（ApiDoc 权威 FormId=GL_Rpt_MultiCashFlow）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_RPT_MultiDailyReport": {
        "name": "多账簿日报表",
        "alias": ["多账簿日报表", "多账簿日报"],
        "desc": "总账-多账簿日报表（ApiDoc 权威 FormId=GL_RPT_MultiDailyReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_RPT_QTYGeneralLedger": {
        "name": "数量金额总账",
        "alias": ["数量金额总账", "数量金额总账"],
        "desc": "总账-数量金额总账（ApiDoc 权威 FormId=GL_RPT_QTYGeneralLedger）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_RPT_SingAllocateExHis": {
        "name": "调汇历史信息表",
        "alias": ["调汇历史信息表", "调汇历史信息"],
        "desc": "总账-调汇历史信息表（ApiDoc 权威 FormId=GL_RPT_SingAllocateExHis）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_RPT_Summary": {
        "name": "摘要汇总表",
        "alias": ["摘要汇总表", "摘要汇总"],
        "desc": "总账-摘要汇总表（ApiDoc 权威 FormId=GL_RPT_Summary）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "GL_RPT_TrialBalance": {
        "name": "试算平衡表",
        "alias": ["试算平衡表", "试算平衡"],
        "desc": "总账-试算平衡表（ApiDoc 权威 FormId=GL_RPT_TrialBalance）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "SGL_CdpAuto": {
        "name": "自定义API",
        "alias": ["自定义API"],
        "desc": "总账-自定义API（ApiDoc 权威 FormId=SGL_CdpAuto）。类型：单据。 ⚠️本机账套元数据抓取失败（FAIL:标识为“SGL_CdpAuto”的业务对象不存在，或者被删除。），FormId 来自 ApiDoc 权威数据但本账套可能未启用，首次使用前请 get_fields 验证。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "单据", "待验": "本机账套未启用或权限不足，首次使用须 get_fields 确认"},
    },

    # ── 财务会计/应收款管理（ApiDoc 权威 FormId，2026-12-07） ──
    "AR_AdFinalExchangeRate": {
        "name": "应收期末调汇单",
        "alias": ["应收期末调汇单"],
        "desc": "应收款管理-应收期末调汇单（ApiDoc 权威 FormId=AR_AdFinalExchangeRate）。类型：基础资料。基础资料对象，保存用 kingdee_save_bill，无提交/审核动作。",
        "fields": "FDate,FDOCUMENTSTATUS,FCONTACTUNIT,FSETTLEORGID,FBillTypeID",
        "db_tables": ["T_AR_AdjustmentExchange", "T_AR_AdjustmentExchangeEntry"],
        "business_rules": {"类型": "基础资料"},
    },
    "AR_AdjustExchangeRate": {
        "name": "应收调汇单",
        "alias": ["应收调汇单"],
        "desc": "应收款管理-应收调汇单（ApiDoc 权威 FormId=AR_AdjustExchangeRate）。类型：基础资料。基础资料对象，保存用 kingdee_save_bill，无提交/审核动作。",
        "fields": "FDate,FDOCUMENTSTATUS,FCONTACTUNIT,FSETTLEORGID,FBillTypeID",
        "db_tables": ["T_AR_AdjustmentExchange", "T_AR_AdjustmentExchangeEntry"],
        "business_rules": {"类型": "基础资料"},
    },
    "AR_AgingAnalysis": {
        "name": "应收款账龄分析表",
        "alias": ["应收款账龄分析表", "应收款账龄分析"],
        "desc": "应收款管理-应收款账龄分析表（ApiDoc 权威 FormId=AR_AgingAnalysis）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AR_BADDEBT": {
        "name": "坏账准备计提单",
        "alias": ["坏账准备计提单"],
        "desc": "应收款管理-坏账准备计提单（ApiDoc 权威 FormId=AR_BADDEBT）。类型：单据。",
        "fields": "FDate,FCONTACTUNIT,FSETTLEORGID",
        "db_tables": ["T_AR_BADDEBT", "T_AR_BADDEBTENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "AR_BadDebtAnalysis": {
        "name": "计提坏账准备",
        "alias": ["计提坏账准备", "计提坏账准备"],
        "desc": "应收款管理-计提坏账准备（ApiDoc 权威 FormId=AR_BadDebtAnalysis）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AR_BADDebtLoss": {
        "name": "坏账损失单",
        "alias": ["坏账损失单"],
        "desc": "应收款管理-坏账损失单（ApiDoc 权威 FormId=AR_BADDebtLoss）。类型：单据。",
        "fields": "FDate,FDOCUMENTSTATUS,FCONTACTUNIT,FSETTLEORGID,FBillTypeID",
        "db_tables": ["T_AR_Matck", "T_AR_MatckEntry"],
        "business_rules": {"类型": "单据"},
    },
    "AR_BADDEBTRECOVEY": {
        "name": "坏账收回单",
        "alias": ["坏账收回单"],
        "desc": "应收款管理-坏账收回单（ApiDoc 权威 FormId=AR_BADDEBTRECOVEY）。类型：单据。",
        "fields": "FDate,FDOCUMENTSTATUS,FCONTACTUNIT,FSETTLEORGID,FBillTypeID",
        "db_tables": ["T_AR_Matck", "T_AR_MatckEntry"],
        "business_rules": {"类型": "单据"},
    },
    "AR_BillingMatchScheme": {
        "name": "应收开票核销方案",
        "alias": ["应收开票核销方案"],
        "desc": "应收款管理-应收开票核销方案（ApiDoc 权威 FormId=AR_BillingMatchScheme）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_AR_BillingMatchScheme", "T_AR_BillingMatchSchemeEntry"],
        "business_rules": {"类型": "单据"},
    },
    "AR_BillTimelyMatchScheme": {
        "name": "应收开票定时核销方案",
        "alias": ["应收开票定时核销方案"],
        "desc": "应收款管理-应收开票定时核销方案（ApiDoc 权威 FormId=AR_BillTimelyMatchScheme）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_AR_TIMELYMATCH", "T_AR_TIMELYMATCHENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "AP_ContactDetail": {
        "name": "往来对账明细表",
        "alias": ["往来对账明细表", "往来对账明细"],
        "desc": "应收款管理-往来对账明细表（ApiDoc 权威 FormId=AP_ContactDetail）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AR_InnerRecClear": {
        "name": "内部应收清理单",
        "alias": ["内部应收清理单"],
        "desc": "应收款管理-内部应收清理单（ApiDoc 权威 FormId=AR_InnerRecClear）。类型：单据。",
        "fields": "FDate,FDOCUMENTSTATUS,FCONTACTUNIT,FSETTLEORGID,FBillTypeID",
        "db_tables": ["T_AR_InnerRecClear", "T_AR_InnerRecClearEntry"],
        "business_rules": {"类型": "单据"},
    },
    "AR_IVDetailReport": {
        "name": "应收未开票明细表",
        "alias": ["应收未开票明细表", "应收未开票明细"],
        "desc": "应收款管理-应收未开票明细表（ApiDoc 权威 FormId=AR_IVDetailReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AR_Match": {
        "name": "应收核销单",
        "alias": ["应收核销单"],
        "desc": "应收款管理-应收核销单（ApiDoc 权威 FormId=AR_Match）。类型：单据。",
        "fields": "FDate,FDOCUMENTSTATUS,FCONTACTUNIT,FSETTLEORGID,FBillTypeID",
        "db_tables": ["T_AR_Matck", "T_AR_MatckEntry"],
        "business_rules": {"类型": "单据"},
    },
    "AR_MatchScheme": {
        "name": "应收收款核销方案",
        "alias": ["应收收款核销方案"],
        "desc": "应收款管理-应收收款核销方案（ApiDoc 权威 FormId=AR_MatchScheme）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_AR_MatchScheme", "T_AR_MatchSchemeEntry"],
        "business_rules": {"类型": "单据"},
    },
    "AR_MaturedDebt": {
        "name": "到期债权表",
        "alias": ["到期债权表", "到期债权"],
        "desc": "应收款管理-到期债权表（ApiDoc 权威 FormId=AR_MaturedDebt）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AR_OutStockNotReceiveGoodSold": {
        "name": "已出库未应收明细表",
        "alias": ["已出库未应收明细表", "已出库未应收明细"],
        "desc": "应收款管理-已出库未应收明细表（ApiDoc 权威 FormId=AR_OutStockNotReceiveGoodSold）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AR_PAYDETAILREPORT": {
        "name": "应收款明细表",
        "alias": ["应收款明细表", "应收款明细"],
        "desc": "应收款管理-应收款明细表（ApiDoc 权威 FormId=AR_PAYDETAILREPORT）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AR_RECEIVABLEOPENDETAIL": {
        "name": "应收单开票核销明细表",
        "alias": ["应收单开票核销明细表", "应收单开票核销明细"],
        "desc": "应收款管理-应收单开票核销明细表（ApiDoc 权威 FormId=AR_RECEIVABLEOPENDETAIL）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AR_SumReport": {
        "name": "应收款汇总表",
        "alias": ["应收款汇总表", "应收款汇总"],
        "desc": "应收款管理-应收款汇总表（ApiDoc 权威 FormId=AR_SumReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AR_TimelyMatchScheme": {
        "name": "应收收款定时核销方案",
        "alias": ["应收收款定时核销方案"],
        "desc": "应收款管理-应收收款定时核销方案（ApiDoc 权威 FormId=AR_TimelyMatchScheme）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_AR_TIMELYMATCH", "T_AR_TIMELYMATCHentry"],
        "business_rules": {"类型": "单据"},
    },
    "AR_TraceReport": {
        "name": "应收单跟踪表",
        "alias": ["应收单跟踪表", "应收单跟踪"],
        "desc": "应收款管理-应收单跟踪表（ApiDoc 权威 FormId=AR_TraceReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },

    # ── 财务会计/应付款管理（ApiDoc 权威 FormId，2026-12-07） ──
    "AP_AdFinalExchangeRate": {
        "name": "应付期末调汇单",
        "alias": ["应付期末调汇单"],
        "desc": "应付款管理-应付期末调汇单（ApiDoc 权威 FormId=AP_AdFinalExchangeRate）。类型：基础资料。基础资料对象，保存用 kingdee_save_bill，无提交/审核动作。",
        "fields": "FDate,FDOCUMENTSTATUS,FCONTACTUNIT,FSETTLEORGID,FBillTypeID",
        "db_tables": ["T_AP_AdjustmentExchange", "T_AP_AdjustmentExchangeEntry"],
        "business_rules": {"类型": "基础资料"},
    },
    "AP_AdjustExchangeRate": {
        "name": "应付调汇单",
        "alias": ["应付调汇单"],
        "desc": "应付款管理-应付调汇单（ApiDoc 权威 FormId=AP_AdjustExchangeRate）。类型：基础资料。基础资料对象，保存用 kingdee_save_bill，无提交/审核动作。",
        "fields": "FDate,FDOCUMENTSTATUS,FCONTACTUNIT,FSETTLEORGID,FBillTypeID",
        "db_tables": ["T_AP_AdjustmentExchange", "T_AP_AdjustmentExchangeEntry"],
        "business_rules": {"类型": "基础资料"},
    },
    "AP_AgingAnalysis": {
        "name": "应付款账龄分析表",
        "alias": ["应付款账龄分析表", "应付款账龄分析"],
        "desc": "应付款管理-应付款账龄分析表（ApiDoc 权威 FormId=AP_AgingAnalysis）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AP_BillingMatchScheme": {
        "name": "应付开票核销方案",
        "alias": ["应付开票核销方案"],
        "desc": "应付款管理-应付开票核销方案（ApiDoc 权威 FormId=AP_BillingMatchScheme）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_AP_BillingMatchScheme", "T_AP_BillingMatchSchemeEntry"],
        "business_rules": {"类型": "单据"},
    },
    "AP_BillTimelyMatchScheme": {
        "name": "应付开票定时核销方案",
        "alias": ["应付开票定时核销方案"],
        "desc": "应付款管理-应付开票定时核销方案（ApiDoc 权威 FormId=AP_BillTimelyMatchScheme）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_AR_TIMELYMATCH", "T_AR_TIMELYMATCHENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "AP_ContactDetail": {
        "name": "往来对账明细表",
        "alias": ["往来对账明细表", "往来对账明细"],
        "desc": "应付款管理-往来对账明细表（ApiDoc 权威 FormId=AP_ContactDetail）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AP_InnerPayClear": {
        "name": "内部应付清理单",
        "alias": ["内部应付清理单"],
        "desc": "应付款管理-内部应付清理单（ApiDoc 权威 FormId=AP_InnerPayClear）。类型：单据。",
        "fields": "FDate,FDOCUMENTSTATUS,FCONTACTUNIT,FSETTLEORGID,FBillTypeID",
        "db_tables": ["T_AP_InnerpayClear", "T_AP_InnerpayClearEntry"],
        "business_rules": {"类型": "单据"},
    },
    "AP_IVDetailReport": {
        "name": "应付未开票明细表",
        "alias": ["应付未开票明细表", "应付未开票明细"],
        "desc": "应付款管理-应付未开票明细表（ApiDoc 权威 FormId=AP_IVDetailReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AP_MaintainPrice": {
        "name": "价格维护表",
        "alias": ["价格维护表"],
        "desc": "应付款管理-价格维护表（ApiDoc 权威 FormId=AP_MaintainPrice）。类型：单据。",
        "fields": "FSupplierId,FMaterialId,FCurrencyId,FCancelStatus,FName",
        "db_tables": ["T_AP_MAINTAINPRICE", "T_AP_MAINTAINPRICEENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "AP_Match": {
        "name": "应付核销单",
        "alias": ["应付核销单"],
        "desc": "应付款管理-应付核销单（ApiDoc 权威 FormId=AP_Match）。类型：单据。",
        "fields": "FDate,FDOCUMENTSTATUS,FCONTACTUNIT,FSETTLEORGID,FBillTypeID",
        "db_tables": ["T_AP_Matck", "T_AP_MatckEntry"],
        "business_rules": {"类型": "单据"},
    },
    "AP_MatchScheme": {
        "name": "应付付款核销方案",
        "alias": ["应付付款核销方案"],
        "desc": "应付款管理-应付付款核销方案（ApiDoc 权威 FormId=AP_MatchScheme）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_AP_MatchScheme", "T_AP_MatchSchemeEntry"],
        "business_rules": {"类型": "单据"},
    },
    "AP_MaturedDebt": {
        "name": "到期债务表",
        "alias": ["到期债务表", "到期债务"],
        "desc": "应付款管理-到期债务表（ApiDoc 权威 FormId=AP_MaturedDebt）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AP_PAYABLEOPENDETAIL": {
        "name": "应付单开票核销明细表",
        "alias": ["应付单开票核销明细表", "应付单开票核销明细"],
        "desc": "应付款管理-应付单开票核销明细表（ApiDoc 权威 FormId=AP_PAYABLEOPENDETAIL）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AP_PAYDETAILREPORT": {
        "name": "应付款明细表",
        "alias": ["应付款明细表", "应付款明细"],
        "desc": "应付款管理-应付款明细表（ApiDoc 权威 FormId=AP_PAYDETAILREPORT）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AP_SumReport": {
        "name": "应付款汇总表",
        "alias": ["应付款汇总表", "应付款汇总"],
        "desc": "应付款管理-应付款汇总表（ApiDoc 权威 FormId=AP_SumReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "AP_TimelyMatchScheme": {
        "name": "应付付款定时核销方案",
        "alias": ["应付付款定时核销方案"],
        "desc": "应付款管理-应付付款定时核销方案（ApiDoc 权威 FormId=AP_TimelyMatchScheme）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_AR_TIMELYMATCH", "T_AR_TIMELYMATCHENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "AP_TraceReport": {
        "name": "应付单跟踪表",
        "alias": ["应付单跟踪表", "应付单跟踪"],
        "desc": "应付款管理-应付单跟踪表（ApiDoc 权威 FormId=AP_TraceReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },

    # ── 财务会计/出纳管理（ApiDoc 权威 FormId，2026-12-07） ──
    "AP_REFUNDBILL": {
        "name": "付款退款单",
        "alias": ["付款退款单"],
        "desc": "出纳管理-付款退款单（ApiDoc 权威 FormId=AP_REFUNDBILL）。类型：单据。",
        "fields": "FDATE,FDOCUMENTSTATUS,FCONTACTUNIT,FQTY,FSETTLEORGID,FBillTypeID,FCancelStatus",
        "db_tables": ["T_AP_REFUNDBILL", "T_AP_REFUNDBILLENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_ALTERAPPLY": {
        "name": "银行账户变更单",
        "alias": ["银行账户变更单"],
        "desc": "出纳管理-银行账户变更单（ApiDoc 权威 FormId=CN_ALTERAPPLY）。类型：单据。",
        "fields": "FDate,FName",
        "db_tables": ["t_CN_ALTERAPPLY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_BALADJUSTMENT": {
        "name": "余额调节表",
        "alias": ["余额调节表", "余额调节"],
        "desc": "出纳管理-余额调节表（ApiDoc 权威 FormId=CN_BALADJUSTMENT）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_BANKACNTBALINIT": {
        "name": "银行存款期初",
        "alias": ["银行存款期初"],
        "desc": "出纳管理-银行存款期初（ApiDoc 权威 FormId=CN_BANKACNTBALINIT）。类型：单据。",
        "fields": "FDate,FCurrencyId",
        "db_tables": ["T_CN_BANKACNTBALINIT", "T_CN_BANKACNTBALINITENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_BANKACNTSTATE": {
        "name": "银行对账单",
        "alias": ["银行对账单"],
        "desc": "出纳管理-银行对账单（ApiDoc 权威 FormId=CN_BANKACNTSTATE）。类型：单据。",
        "fields": "FCurrencyId,FBillTypeID,FCancelStatus",
        "db_tables": ["T_CN_BANKACNTSTATE", "T_CN_BANKACNTSTATEENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_BankDailyReport": {
        "name": "银行存款日报表",
        "alias": ["银行存款日报表", "银行存款日报"],
        "desc": "出纳管理-银行存款日报表（ApiDoc 权威 FormId=CN_BankDailyReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_BankDetailReport": {
        "name": "银行存款流水账",
        "alias": ["银行存款流水账", "银行存款流水账"],
        "desc": "出纳管理-银行存款流水账（ApiDoc 权威 FormId=CN_BankDetailReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_BankJournal": {
        "name": "银行存款日记账",
        "alias": ["银行存款日记账", "银行存款日记账"],
        "desc": "出纳管理-银行存款日记账（ApiDoc 权威 FormId=CN_BankJournal）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_BANKSTATESOLUTION": {
        "name": "银行对账导入方案",
        "alias": ["银行对账导入方案"],
        "desc": "出纳管理-银行对账导入方案（ApiDoc 权威 FormId=CN_BANKSTATESOLUTION）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_CN_BANKSTATESOLUTION", "T_CN_BANKSTATESLTENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_BANKTRANSBILL": {
        "name": "银行转账单",
        "alias": ["银行转账单"],
        "desc": "出纳管理-银行转账单（ApiDoc 权威 FormId=CN_BANKTRANSBILL）。类型：单据。",
        "fields": "FDATE,FAmount,FBillTypeID,FCancelStatus",
        "db_tables": ["T_CN_BANKTRANSBILL", "T_CN_BANKTRANSBILLENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_BILLPAYABLE": {
        "name": "应付票据",
        "alias": ["应付票据"],
        "desc": "出纳管理-应付票据（ApiDoc 权威 FormId=CN_BILLPAYABLE）。类型：单据。",
        "fields": "FDate,FCONTACTUNIT,FSETTLEORGID,FCancelStatus",
        "db_tables": ["T_CN_BILLPAYABLE", "V_CN_BILLPAYABLEPAYBILL"],
        "business_rules": {"类型": "单据"},
    },
    "CN_BILLPAYSETTLE": {
        "name": "应付票据结算单",
        "alias": ["应付票据结算单"],
        "desc": "出纳管理-应付票据结算单（ApiDoc 权威 FormId=CN_BILLPAYSETTLE）。类型：单据。",
        "fields": "FDate,FCONTACTUNIT,FSETTLEORGID,FBillTypeID,FCancelStatus",
        "db_tables": ["T_CN_BILLPAYSETTLE", "T_CN_BILLPAYSETTLEENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_BILLRECEIVABLE": {
        "name": "应收票据",
        "alias": ["应收票据"],
        "desc": "出纳管理-应收票据（ApiDoc 权威 FormId=CN_BILLRECEIVABLE）。类型：单据。",
        "fields": "FDate,FCONTACTUNIT,FSETTLEORGID,FCancelStatus",
        "db_tables": ["T_CN_BILLRECEIVABLE", "T_CN_BILLRECEIVABLEENDORSE"],
        "business_rules": {"类型": "单据"},
    },
    "CN_BILLRECEXCREPORT": {
        "name": "应收票据执行明细",
        "alias": ["应收票据执行明细", "应收票据执行明细"],
        "desc": "出纳管理-应收票据执行明细（ApiDoc 权威 FormId=CN_BILLRECEXCREPORT）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_BillRecReport": {
        "name": "应收票据使用流水",
        "alias": ["应收票据使用流水", "应收票据使用流水"],
        "desc": "出纳管理-应收票据使用流水（ApiDoc 权威 FormId=CN_BillRecReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_BILLRECSETTLE": {
        "name": "应收票据结算单",
        "alias": ["应收票据结算单"],
        "desc": "出纳管理-应收票据结算单（ApiDoc 权威 FormId=CN_BILLRECSETTLE）。类型：单据。",
        "fields": "FDate,FCONTACTUNIT,FSETTLEORGID,FBillTypeID,FCancelStatus",
        "db_tables": ["T_CN_BILLRECSETTLE", "T_CN_BILLRECSETTLEENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_BILLRECTRANSACTREPORT": {
        "name": "应收票据收发存明细表",
        "alias": ["应收票据收发存明细表", "应收票据收发存明细"],
        "desc": "出纳管理-应收票据收发存明细表（ApiDoc 权威 FormId=CN_BILLRECTRANSACTREPORT）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_BLENDDATA": {
        "name": "银行存款勾对记录",
        "alias": ["银行存款勾对记录"],
        "desc": "出纳管理-银行存款勾对记录（ApiDoc 权威 FormId=CN_BLENDDATA）。类型：基础资料。基础资料对象，保存用 kingdee_save_bill，无提交/审核动作。",
        "fields": "FDate",
        "db_tables": ["T_CN_BLENDDATA", "T_CN_BLENDDATAENTRY"],
        "business_rules": {"类型": "基础资料"},
    },
    "CN_CancelApply": {
        "name": "银行账户销户单",
        "alias": ["银行账户销户单"],
        "desc": "出纳管理-银行账户销户单（ApiDoc 权威 FormId=CN_CancelApply）。类型：单据。",
        "fields": "FDate,FName",
        "db_tables": ["T_CN_CANCELAPPLY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_CASHACCESSBILL": {
        "name": "现金存取单",
        "alias": ["现金存取单"],
        "desc": "出纳管理-现金存取单（ApiDoc 权威 FormId=CN_CASHACCESSBILL）。类型：单据。",
        "fields": "FDATE,FAmount,FBillTypeID,FCancelStatus",
        "db_tables": ["T_CN_CASHACCESSBILL", "T_CN_CASHACCESSBILLENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_CASHBALINIT": {
        "name": "现金期初",
        "alias": ["现金期初"],
        "desc": "出纳管理-现金期初（ApiDoc 权威 FormId=CN_CASHBALINIT）。类型：单据。",
        "fields": "FDate,FAmount",
        "db_tables": ["T_CN_CASHBALINIT", "T_CN_CASHBALINITENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_CashDailyReport": {
        "name": "现金日报表",
        "alias": ["现金日报表", "现金日报"],
        "desc": "出纳管理-现金日报表（ApiDoc 权威 FormId=CN_CashDailyReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_CashDetailReport": {
        "name": "现金流水账",
        "alias": ["现金流水账", "现金流水账"],
        "desc": "出纳管理-现金流水账（ApiDoc 权威 FormId=CN_CashDetailReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_CASHFEXCHANGBILL": {
        "name": "现金购汇单",
        "alias": ["现金购汇单"],
        "desc": "出纳管理-现金购汇单（ApiDoc 权威 FormId=CN_CASHFEXCHANGBILL）。类型：单据。",
        "fields": "FDate,FBillTypeID",
        "db_tables": ["T_CN_CASHFEXCHANGBILL", "T_CN_CASHFEXCHANGBILLENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_CashJournal": {
        "name": "现金日记账",
        "alias": ["现金日记账", "现金日记账"],
        "desc": "出纳管理-现金日记账（ApiDoc 权威 FormId=CN_CashJournal）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_CASHTRANSBILL": {
        "name": "现金转账单",
        "alias": ["现金转账单"],
        "desc": "出纳管理-现金转账单（ApiDoc 权威 FormId=CN_CASHTRANSBILL）。类型：单据。",
        "fields": "FDATE,FAMOUNT,FBillTypeID,FCancelStatus",
        "db_tables": ["T_CN_CASHTRANSBILL", "T_CN_CASHTRANSBILLENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_CHEQUEMANAGE": {
        "name": "支票管理",
        "alias": ["支票管理"],
        "desc": "出纳管理-支票管理（ApiDoc 权威 FormId=CN_CHEQUEMANAGE）。类型：单据。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": ["T_CN_CHEQUEMANAGE"],
        "business_rules": {"类型": "单据"},
    },
    "CN_CHEQUEPURCHASE": {
        "name": "支票购置",
        "alias": ["支票购置"],
        "desc": "出纳管理-支票购置（ApiDoc 权威 FormId=CN_CHEQUEPURCHASE）。类型：单据。",
        "fields": "FNumber",
        "db_tables": ["T_CN_CHEQUEPURCHASE"],
        "business_rules": {"类型": "单据"},
    },
    "CN_DISCOUNTAPPLY": {
        "name": "贴现申请单",
        "alias": ["贴现申请单"],
        "desc": "出纳管理-贴现申请单（ApiDoc 权威 FormId=CN_DISCOUNTAPPLY）。类型：单据。",
        "fields": "FDate,FCurrencyId,FCancelStatus",
        "db_tables": ["T_CN_DISCOUNTAPPLY", "T_CN_DISCOUNTAPPLYENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_FinalReconReport": {
        "name": "出纳期末对账",
        "alias": ["出纳期末对账", "出纳期末对账"],
        "desc": "出纳管理-出纳期末对账（ApiDoc 权威 FormId=CN_FinalReconReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_FundPositionReport": {
        "name": "资金头寸表",
        "alias": ["资金头寸表", "资金头寸"],
        "desc": "出纳管理-资金头寸表（ApiDoc 权威 FormId=CN_FundPositionReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_FundsTransferRepayRpt": {
        "name": "资金调拨还款统计表",
        "alias": ["资金调拨还款统计表", "资金调拨还款统计"],
        "desc": "出纳管理-资金调拨还款统计表（ApiDoc 权威 FormId=CN_FundsTransferRepayRpt）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 ⚠️本机账套元数据抓取失败（EXC:timed out），FormId 来自 ApiDoc 权威数据但本账套可能未启用，首次使用前请 get_fields 验证。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表", "待验": "本机账套未启用或权限不足，首次使用须 get_fields 确认"},
    },
    "CN_InnerAccountAdjust": {
        "name": "内部账户调整单",
        "alias": ["内部账户调整单"],
        "desc": "出纳管理-内部账户调整单（ApiDoc 权威 FormId=CN_InnerAccountAdjust）。类型：单据。",
        "fields": "FDate,FAmount,FBillTypeID,FCancelStatus",
        "db_tables": ["T_CN_INNERACCTADJUST", "T_CN_INNERACCTADJUSTENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_InnerActAnalysicReport": {
        "name": "内部账户账龄分析表",
        "alias": ["内部账户账龄分析表", "内部账户账龄分析"],
        "desc": "出纳管理-内部账户账龄分析表（ApiDoc 权威 FormId=CN_InnerActAnalysicReport）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 ⚠️本机账套元数据抓取失败（EXC:timed out），FormId 来自 ApiDoc 权威数据但本账套可能未启用，首次使用前请 get_fields 验证。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表", "待验": "本机账套未启用或权限不足，首次使用须 get_fields 确认"},
    },
    "CN_INNERACTINIT": {
        "name": "收付内部账户期初",
        "alias": ["收付内部账户期初"],
        "desc": "出纳管理-收付内部账户期初（ApiDoc 权威 FormId=CN_INNERACTINIT）。类型：单据。",
        "fields": "FDate",
        "db_tables": ["T_CN_INNERACTINIT", "T_CN_INNERACTINITENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_INTELLIGENTBLENDRPT": {
        "name": "银行存款智能对账报告",
        "alias": ["银行存款智能对账报告"],
        "desc": "出纳管理-银行存款智能对账报告（ApiDoc 权威 FormId=CN_INTELLIGENTBLENDRPT）。类型：基础资料。基础资料对象，保存用 kingdee_save_bill，无提交/审核动作。",
        "fields": "FCurrencyId",
        "db_tables": ["T_CN_INTELLIGENTBLENDRPT", "T_CN_INTEBLENDRPTENTRY"],
        "business_rules": {"类型": "基础资料"},
    },
    "CN_JOURNAL": {
        "name": "手工日记账",
        "alias": ["手工日记账"],
        "desc": "出纳管理-手工日记账（ApiDoc 权威 FormId=CN_JOURNAL）。类型：单据。",
        "fields": "FDATE,FBillTypeID,FCancelStatus",
        "db_tables": ["T_CN_JOURNAL", "T_CN_JOURNALENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_OpenApply": {
        "name": "开户申请单",
        "alias": ["开户申请单"],
        "desc": "出纳管理-开户申请单（ApiDoc 权威 FormId=CN_OpenApply）。类型：单据。",
        "fields": "FDate,FName",
        "db_tables": ["t_CN_OpenApply"],
        "business_rules": {"类型": "单据"},
    },
    "CN_PayBillBalRpt": {
        "name": "应付票据余额明细表",
        "alias": ["应付票据余额明细表", "应付票据余额明细"],
        "desc": "出纳管理-应付票据余额明细表（ApiDoc 权威 FormId=CN_PayBillBalRpt）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_PAYINFOCHANGEREC": {
        "name": "支付信息变更单",
        "alias": ["支付信息变更单"],
        "desc": "出纳管理-支付信息变更单（ApiDoc 权威 FormId=CN_PAYINFOCHANGEREC）。类型：单据。",
        "fields": "FDate,FAmount,FSETTLEORGID",
        "db_tables": ["T_CN_PAYINFOCHANGEREC", "T_CN_PAYINFOCHANGERECENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "CN_RECEIPTTRADESETTING": {
        "name": "电子回单匹配依据设置",
        "alias": ["电子回单匹配依据设置"],
        "desc": "出纳管理-电子回单匹配依据设置（ApiDoc 权威 FormId=CN_RECEIPTTRADESETTING）。类型：单据。",
        "fields": "FDOCUMENTSTATUS",
        "db_tables": ["T_CN_RECEIPTTRADESETTING"],
        "business_rules": {"类型": "单据"},
    },
    "CN_ReceivableBillBalRpt": {
        "name": "应收票据余额表",
        "alias": ["应收票据余额表", "应收票据余额"],
        "desc": "出纳管理-应收票据余额表（ApiDoc 权威 FormId=CN_ReceivableBillBalRpt）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "CN_RECPAYPURPOSE": {
        "name": "收付款用途",
        "alias": ["收付款用途"],
        "desc": "出纳管理-收付款用途（ApiDoc 权威 FormId=CN_RECPAYPURPOSE）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_CN_RECPAYPURPOSE"],
        "business_rules": {"类型": "单据"},
    },
    "SC_FundsTransf": {
        "name": "资金调拨单",
        "alias": ["资金调拨单"],
        "desc": "出纳管理-资金调拨单（ApiDoc 权威 FormId=SC_FundsTransf）。类型：单据。",
        "fields": "FDate,FAmount,FBillTypeID,FCancelStatus",
        "db_tables": ["T_SC_FUNDSTRANSF", "T_SC_FUNDSTRANSFENTRY"],
        "business_rules": {"类型": "单据"},
    },

    # ── 生产制造/计划管理（ApiDoc 权威 FormId，2026-12-07） ──
    "PLN_DEMANDSPLITSET": {
        "name": "净需求拆分",
        "alias": ["净需求拆分"],
        "desc": "计划管理-净需求拆分（ApiDoc 权威 FormId=PLN_DEMANDSPLITSET）。类型：单据。",
        "fields": "FSupplierId,FMaterialId,FName,FNumber",
        "db_tables": ["T_PLN_DEMANDSPLITSET", "T_PLN_DEMANDSPLITSETENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "PLN_FOChange": {
        "name": "预测单变更单",
        "alias": ["预测单变更单"],
        "desc": "计划管理-预测单变更单（ApiDoc 权威 FormId=PLN_FOChange）。类型：单据。",
        "fields": "FDate,FQty,FBillTypeID",
        "db_tables": ["T_PLN_FOCHANGE", "T_PLN_FOCHANGEENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "PLN_InvReserveAnalyzeRpt": {
        "name": "库存预留关系查询",
        "alias": ["库存预留关系查询", "库存预留关系查询"],
        "desc": "计划管理-库存预留关系查询（ApiDoc 权威 FormId=PLN_InvReserveAnalyzeRpt）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "PLN_MANUFACTUREPOLICY": {
        "name": "制造策略",
        "alias": ["制造策略"],
        "desc": "计划管理-制造策略（ApiDoc 权威 FormId=PLN_MANUFACTUREPOLICY）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_PLN_MANUFACTUREPOLICY"],
        "business_rules": {"类型": "单据"},
    },
    "PLN_MRPCALCWIZARD": {
        "name": "计划运算向导",
        "alias": ["计划运算向导", "MRP运算向导", "跑MRP", "计划运算"],
        "desc": "计划管理-计划运算向导（FormId 来自反编译 MFGFormIdConst.cs:948 + 本机真机 QueryBusinessInfo 实测）。类型：动态表单。⚠️ WebAPI 虽能查到该对象，但其 Operations 仅查询/批量保存/审批/切换组织，**无『运算『操作码**，不能用 ExecuteOperation 触发 MRP 运算——运算须服务端插件调 IMrpComputeService.RunMrp（详见需求文档 4.1 节）。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "动态表单"},
    },
    "PLN_MRPCALCBILL": {
        "name": "MRP运算单据",
        "alias": ["MRP运算单据", "MRP计算单"],
        "desc": "计划管理-MRP运算单据（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：单据。真机标准操作：Delete,Save,View。",
        "fields": "FPlanSchemaId,FBillNo,FStartDate,FEndDate,FDescription,FStatus,FMrpModelId,FIsMrpPlan,FIsMpsPlan,FComputeDate,FContextXml,FIsPreciseSelBill,FCreatorId,FIsSimCal,FClearRLException,FIsOnlyShowUnCalcSO,FIsOnlyNoCalDemandBill",
        "db_tables": ["T_MRP_COMPUTEBILL", "T_MRP_MATERIALDATA", "T_MRP_DEMANDDATA", "T_MRP_SUPPLYDATA", "T_MRP_EXCEPTIONDATA", "T_MRP_COMPUTEDATA", "T_MRP_PLANAREADATA", "T_MRP_PROGRESSDATA", "T_MRP_NETADJUSTDATA", "T_MRP_DEMANDDATA_SRC", "T_MRP_WRITEOFFRELATION"],
        "business_rules": {"类型": "单据"},
    },
    "PLN_MRPLOG": {
        "name": "运算日志",
        "alias": ["运算日志", "MRP运算日志"],
        "desc": "计划管理-运算日志（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：单据。真机标准操作：Delete,View。",
        "fields": "FDocumentStatus,FForbidStatus,FName,FNumber,FModifierId,FCreatorId,FCreateDate,FModifyDate,FDescription,FForbidDate,FApproveDate,FForbidderId,FApproverId,FSchemeId,FStartDate,FEndDate,FComputeId,FWillEffectDate",
        "db_tables": ["T_PLN_MRPLOG", "T_PLN_MRPLOGENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "MRP_PLANORDER": {
        "name": "计划订单(MRP模型)",
        "alias": ["计划订单MRP模型", "MRP计划订单"],
        "desc": "计划管理-计划订单(MRP模型)（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：单据。真机标准操作：Delete,Draft,Save,View,Submit,Audit,UnAudit,CancelAssign,Push,HandClose,HandUnClose,DemandConfirm,SupplyConfirm。",
        "fields": "FBillNo,FDocumentStatus,FCreatorId,FCreateDate,FModifierId,FModifyDate,FApproveDate,FApproverId,FDescription,FBillTypeID,FMaterialId,FBomId,FDemandQty,FOrderQty,FSugQty,FFirmQty,FDemandDate,FPlanStartDate",
        "db_tables": ["T_PLN_PLANORDER", "T_PLN_PLBOMENTRY", "T_PLN_PLCOBYENTRY", "T_PLN_PLANORDER_A"],
        "business_rules": {"类型": "单据"},
    },
    "MRP_REQUIREMENTORDER": {
        "name": "组织间需求单(MRP模型)",
        "alias": ["组织间需求单MRP模型", "MRP组织间需求单"],
        "desc": "计划管理-组织间需求单(MRP模型)（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：单据。真机标准操作：Delete,Draft,Save,View,Submit,Audit,UnAudit,Push,HandClose,HandUnClose,CancelAssign。",
        "fields": "FBillNo,FDocumentStatus,FCreatorId,FCreateDate,FModifierId,FModifyDate,FApproveDate,FApproverId,FDescription,FBillTypeID,FMaterialId,FBomId,FDemandQty,FFirmQty,FDemandDate,FFirmFinishDate,FDemandOrgId,FSupplyOrgId",
        "db_tables": ["T_PLN_REQUIREMENTORDER"],
        "business_rules": {"类型": "单据"},
    },
    "MRP_BUSINESSMODEL": {
        "name": "MRP算法模型",
        "alias": ["MRP算法模型", "MRP业务模型"],
        "desc": "计划管理-MRP算法模型（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：基础资料。真机标准操作：Delete,View,Draft,Save,Submit,Audit,UnAudit,Forbid,Enable,CancelAssign。",
        "fields": "FDocumentStatus,FForbidStatus,FName,FNumber,FModifierId,FCreatorId,FCreateDate,FModifyDate,FDescription,FMrpPlugIn",
        "db_tables": ["T_MRP_BIZMODEL", "T_MRP_BIZMODELENTRY"],
        "business_rules": {"类型": "基础资料"},
    },
    "MRP_LOGICUNIT": {
        "name": "MRP逻辑模型",
        "alias": ["MRP逻辑模型"],
        "desc": "计划管理-MRP逻辑模型（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：基础资料。真机标准操作：Delete,View,Draft,Save,Submit,Audit,UnAudit,Forbid,Enable,CancelAssign。",
        "fields": "FDocumentStatus,FForbidStatus,FName,FNumber,FModifierId,FCreatorId,FCreateDate,FModifyDate,FDescription,FLogicUnit",
        "db_tables": ["T_MRP_LOGICUNIT", "T_MRP_LOGICUNITENTRY"],
        "business_rules": {"类型": "基础资料"},
    },
    "MRP_DATAPOLICY": {
        "name": "MRP数据模型",
        "alias": ["MRP数据模型"],
        "desc": "计划管理-MRP数据模型（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：基础资料。真机标准操作：Delete,View,Draft,Save,Submit,Audit,UnAudit,Forbid,Enable,CancelAssign。",
        "fields": "FDocumentStatus,FForbidStatus,FName,FNumber,FModifierId,FCreatorId,FCreateDate,FModifyDate,FDescription,FDataPolicy,FSrcControlEntity,FSrcFormId,FDstFormId,FCanBuildLink,FDstFilter,FDstControlEntity",
        "db_tables": ["T_MRP_DATAPOLICY", "T_MRP_DATAPOLICYENTRY", "T_MRP_DATAPOLICYCLASSENTRY"],
        "business_rules": {"类型": "基础资料"},
    },
    "PLN_SIMUMRPBILL": {
        "name": "计划模拟",
        "alias": ["计划模拟", "MRP模拟"],
        "desc": "计划管理-计划模拟（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：单据。真机标准操作：Save,Delete。",
        "fields": "FBillNo,FSIMUDATE,FSIMUSTATUS,FPlanSchemaId,FDAYSPAN,FSIMUUSERID,FApproverId,FApproveDate,FCreatorId,FModifyDate,FModifierId,FCreateDate,FCloseStatus,FCloseDate,FCloseId,FSimuEndDate,FDocumentStatus,FDescription",
        "db_tables": ["T_PLN_SIMUMRPBILL", "T_PLN_SIMUMRPBILLENTRY", "T_PLN_SIMUMRPODENTRY", "T_PLN_SIMUMRPRLDETAIL"],
        "business_rules": {"类型": "单据"},
    },
    "PLN_MRPPeriodPlan": {
        "name": "MRP周计划",
        "alias": ["MRP周计划"],
        "desc": "计划管理-MRP周计划（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：基础资料。真机标准操作：仅查询。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "基础资料"},
    },
    "MRP_RESERVELINK": {
        "name": "预留关系(MRP模型)",
        "alias": ["预留关系MRP模型", "MRP预留关系"],
        "desc": "计划管理-预留关系(MRP模型)（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：基础资料。真机标准操作：Delete,Draft,Save,View,Submit,Audit,UnAudit,Push。",
        "fields": "FDEMANDORGID,FDEMANDFORMID,FPARENTINTERID,FPARENTBILLNO,FPARENTENTRYID,FMATERIALID,FDEMANDDATE,FPRIORITY,FPARENTFORMID,FDemandENTRYID,FDEMANDINTERID,FDEMANDBILLNO,FSRCINTERID,FSRCENTRYID,FSRCFORMID,FSRCBILLNO,FRESERVETYPE,FBOMENTRYID",
        "db_tables": ["T_PLN_RESERVELINK", "T_PLN_RESERVELINKENTRY"],
        "business_rules": {"类型": "基础资料"},
    },
    "MRP_RESERVELINK_SNAPSHOT": {
        "name": "预留关系(快照模型)",
        "alias": ["预留关系快照模型", "MRP预留关系快照"],
        "desc": "计划管理-预留关系(快照模型)（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：基础资料。真机标准操作：Delete,Draft,Save,View,Submit,Audit,UnAudit,Push。",
        "fields": "FDEMANDORGID,FDEMANDFORMID,FPARENTINTERID,FPARENTBILLNO,FPARENTENTRYID,FMATERIALID,FDEMANDDATE,FPRIORITY,FPARENTFORMID,FDemandENTRYID,FDEMANDINTERID,FDEMANDBILLNO,FSRCINTERID,FSRCENTRYID,FSRCFORMID,FSRCBILLNO,FRESERVETYPE,FBOMENTRYID",
        "db_tables": ["T_MRP_RESERVELINK", "T_MRP_RESERVELINKENTRY"],
        "business_rules": {"类型": "基础资料"},
    },
    "PLN_PLANSCHEME_HIS": {
        "name": "运算方案",
        "alias": ["运算方案", "MRP运算方案"],
        "desc": "计划管理-运算方案（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：单据。真机标准操作：Delete,View,Draft,Save,Submit,Audit,UnAudit,Forbid,Enable,CancelAssign。",
        "fields": "FDocumentStatus,FForbidStatus,FName,FNumber,FDescription,FCreateOrgId,FUseOrgId,FCreatorId,FModifierId,FCreateDate,FModifyDate,FForbidderId,FApproverId,FForbidDate,FApproveDate,FPlanHorizon,FPHTimeUnit,FPlanModel",
        "db_tables": ["T_PLN_MRPOPTION", "T_PLN_MRPDEMANDOPTION", "T_PLN_MRPSTOCKOPTION", "T_PLN_MRPOTHEROPTION", "T_PLN_MRPMERGEOPTION", "T_PLN_MRPRELEASEOPTION", "T_PLN_MRPCALCOPTION", "T_PLN_MRPSUPPLYOPTION", "T_PLN_MRPPLANAREAOPTION", "T_PLN_MRPDSOPTIONENTRY", "T_PLN_MRPDSOPTION"],
        "business_rules": {"类型": "单据"},
    },
    "REM_FeedMtrlPlan": {
        "name": "生产线领送料计划",
        "alias": ["生产线领送料计划", "领送料计划"],
        "desc": "计划管理-生产线领送料计划（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：单据。真机标准操作：Delete,Draft,Save,View,Submit,Audit,UnAudit,CancelAssign,Push。",
        "fields": "FBillNo,FDocumentStatus,FCreatorId,FCreateDate,FModifierId,FModifyDate,FApproverId,FApproveDate,FCancelId,FCancelDate,FCancelStatus,FProductOrgId,FBillTypeID,FProductLineId,FProductLineLocId,FMaterialId,FAssistFlex,FBomId",
        "db_tables": ["T_REM_FEEDMTRLPLAN"],
        "business_rules": {"类型": "单据"},
    },
    "REM_IndepenReqPlan": {
        "name": "生产线独立需求计划",
        "alias": ["生产线独立需求计划", "独立需求计划"],
        "desc": "计划管理-生产线独立需求计划（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：单据。真机标准操作：Delete,Draft,Save,View,Submit,Audit,UnAudit,CancelAssign。",
        "fields": "FBillNo,FDocumentStatus,FCreatorId,FCreateDate,FModifierId,FModifyDate,FApproveDate,FApproverId,FPrdOrgId,FBillDate,FMaterialId,FProductLineId,FNeedDate,FEndDate,FRequiredQuantity,FArrangeFrancisQuantity,FNeedOrgId,FBomId",
        "db_tables": ["T_REM_IndepenReqPlan"],
        "business_rules": {"类型": "单据"},
    },
    "REM_MixedFlowPlan": {
        "name": "生产线混流计划",
        "alias": ["生产线混流计划", "混流计划"],
        "desc": "计划管理-生产线混流计划（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：单据。真机标准操作：Delete,Draft,Save,View,Submit,Audit,UnAudit,CancelAssign,Push。",
        "fields": "FBillNo,FDocumentStatus,FCreatorId,FCreateDate,FModifierId,FModifyDate,FApproveDate,FApproverId,FBillTypeID,FPrdOrgId,FBillDate,FOnlineQuantity,FOfflineQuantity,FPassedQuantity,FScrapQuantity,FPassedSelectQuantity,FScrapSelectQuantity,FScrapInQuantity",
        "db_tables": ["T_REM_MixedFlowPlan"],
        "business_rules": {"类型": "单据"},
    },
    "REM_ProdMainDayPlan": {
        "name": "生产线主线日计划",
        "alias": ["生产线主线日计划", "主线日计划"],
        "desc": "计划管理-生产线主线日计划（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：单据。真机标准操作：Delete,Draft,Save,View,Submit,Audit,UnAudit,CancelAssign,Push。",
        "fields": "FBillNo,FDocumentStatus,FApproverId,FApproveDate,FModifierId,FCreateDate,FCreatorId,FModifyDate,FCancelDate,FCanceler,FCancelStatus,FDescription,FPrdOrgId,FProductLineId,FBillTypeID,FPlanGeneDate,FComputerId,FValidFlag",
        "db_tables": ["T_REM_ProdMainDayPlan", "T_REM_ProdMainDayPlanEntry"],
        "business_rules": {"类型": "单据"},
    },
    "REM_ProdSubDayPlan": {
        "name": "生产线子线日计划",
        "alias": ["生产线子线日计划", "子线日计划"],
        "desc": "计划管理-生产线子线日计划（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：单据。真机标准操作：Delete,Draft,Save,View,Submit,Audit,UnAudit,CancelAssign,Push。",
        "fields": "FBillNo,FDocumentStatus,FApproverId,FApproveDate,FModifierId,FCreateDate,FCreatorId,FModifyDate,FCancelDate,FCanceler,FCancelStatus,FDescription,FPrdOrgId,FProductLineId,FBillTypeID,FPlanGeneDate,FComputerId,FValidFlag",
        "db_tables": ["T_REM_ProdSubDayPlan", "T_REM_ProdSubDayPlanEntry"],
        "business_rules": {"类型": "单据"},
    },
    "SIM_PLANORDER": {
        "name": "模拟计划订单",
        "alias": ["模拟计划订单", "MRP模拟计划订单"],
        "desc": "计划管理-模拟计划订单（FormId 来自反编译 MFGFormIdConst.cs + 本机真机 QueryBusinessInfo 实测）。类型：单据。真机标准操作：Delete,Draft,Save,View,Submit,Audit,UnAudit,CancelAssign,Push。",
        "fields": "FBillNo,FDocumentStatus,FCreatorId,FCreateDate,FModifierId,FModifyDate,FApproveDate,FApproverId,FDescription,FBillTypeID,FMaterialId,FBomId,FDemandQty,FOrderQty,FSugQty,FFirmQty,FDemandDate,FPlanStartDate",
        "db_tables": ["T_SIM_PLANORDER", "T_SIM_PLBOMENTRY", "T_SIM_PLCOBYENTRY", "T_SIM_PLANORDER_A"],
        "business_rules": {"类型": "单据"},
    },
    "PLN_MRPCalDetailRpt": {
        "name": "MRP运算结果明细表",
        "alias": ["MRP运算结果明细表", "MRP运算结果明细"],
        "desc": "计划管理-MRP运算结果明细表（ApiDoc 权威 FormId=PLN_MRPCalDetailRpt）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "PLN_MRPCalSummaryRpt": {
        "name": "MRP运算结果汇总表",
        "alias": ["MRP运算结果汇总表", "MRP运算结果汇总"],
        "desc": "计划管理-MRP运算结果汇总表（ApiDoc 权威 FormId=PLN_MRPCalSummaryRpt）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "PLN_MTOINVConvert": {
        "name": "MTO库存调整",
        "alias": ["MTO库存调整"],
        "desc": "计划管理-MTO库存调整（ApiDoc 权威 FormId=PLN_MTOINVConvert）。类型：单据。",
        "fields": "FMaterialId,FQty,FBillTypeID",
        "db_tables": ["T_PLN_MTOINVCONVERT", "T_PLN_MTOINVCONVERTENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "PLN_MTOINVRelease": {
        "name": "MTO库存释放",
        "alias": ["MTO库存释放"],
        "desc": "计划管理-MTO库存释放（ApiDoc 权威 FormId=PLN_MTOINVRelease）。类型：单据。",
        "fields": "FMaterialId,FQty,FBillTypeID",
        "db_tables": ["T_PLN_MTOINVRELEASE", "T_PLN_MTOINVRELEASEENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "PLN_MtrlSubSuggestionRpt": {
        "name": "物料替代建议表",
        "alias": ["物料替代建议表", "物料替代建议"],
        "desc": "计划管理-物料替代建议表（ApiDoc 权威 FormId=PLN_MtrlSubSuggestionRpt）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "PLN_MtrlSupplyDemandDetailRpt": {
        "name": "物料供需明细表",
        "alias": ["物料供需明细表", "物料供需明细"],
        "desc": "计划管理-物料供需明细表（ApiDoc 权威 FormId=PLN_MtrlSupplyDemandDetailRpt）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "PLN_MtrlSupplyDemandExpRpt": {
        "name": "MRP例外信息查询表",
        "alias": ["MRP例外信息查询表", "MRP例外信息查询"],
        "desc": "计划管理-MRP例外信息查询表（ApiDoc 权威 FormId=PLN_MtrlSupplyDemandExpRpt）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "PLN_MtrlSupplyDemandRpt": {
        "name": "物料供需汇总表",
        "alias": ["物料供需汇总表", "物料供需汇总"],
        "desc": "计划管理-物料供需汇总表（ApiDoc 权威 FormId=PLN_MtrlSupplyDemandRpt）。类型：报表。报表对象走 kingdee_query_report（GetSysReportData），不支持新增/删除/提交/审核。 报表类无业务数据表。",
        "fields": "FBillNo,FDocumentStatus",
        "db_tables": [],
        "business_rules": {"类型": "报表"},
    },
    "PLN_PLANAREA": {
        "name": "计划区",
        "alias": ["计划区"],
        "desc": "计划管理-计划区（ApiDoc 权威 FormId=PLN_PLANAREA）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_PLN_PLANAREA", "T_PLN_PLANAREA_W"],
        "business_rules": {"类型": "单据"},
    },
    "PLN_PLANSCHEME": {
        "name": "计划方案",
        "alias": ["计划方案"],
        "desc": "计划管理-计划方案（ApiDoc 权威 FormId=PLN_PLANSCHEME）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_PLN_MRPOPTION", "T_PLN_MRPDEMANDOPTION"],
        "business_rules": {"类型": "单据"},
    },
    "PLN_PRIORITYCALCULATION": {
        "name": "优先级计算参数",
        "alias": ["优先级计算参数"],
        "desc": "计划管理-优先级计算参数（ApiDoc 权威 FormId=PLN_PRIORITYCALCULATION）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_PLN_PRIORITYOPT", "T_PLN_PRIORITYOPTENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "PLN_REQUIREMENTORDER": {
        "name": "组织间需求单",
        "alias": ["组织间需求单"],
        "desc": "计划管理-组织间需求单（ApiDoc 权威 FormId=PLN_REQUIREMENTORDER）。类型：单据。",
        "fields": "FMaterialId,FBillTypeID",
        "db_tables": ["T_PLN_REQUIREMENTORDER"],
        "business_rules": {"类型": "单据"},
    },
    "PLN_RESERVE": {
        "name": "预留单",
        "alias": ["预留单"],
        "desc": "计划管理-预留单（ApiDoc 权威 FormId=PLN_RESERVE）。类型：单据。",
        "fields": "FCancelStatus",
        "db_tables": ["T_PLN_RESERVEBILL", "T_PLN_RESERVEBILLENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "PLN_SUPPLYMANAGER": {
        "name": "供应来源",
        "alias": ["供应来源"],
        "desc": "计划管理-供应来源（ApiDoc 权威 FormId=PLN_SUPPLYMANAGER）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_PLN_SUPPLYMANAGE", "T_PLN_SUPPLYMANAGEENTRY"],
        "business_rules": {"类型": "单据"},
    },
    "REQ_WRITEOFFSCHEME": {
        "name": "预测冲销方案",
        "alias": ["预测冲销方案"],
        "desc": "计划管理-预测冲销方案（ApiDoc 权威 FormId=REQ_WRITEOFFSCHEME）。类型：单据。",
        "fields": "FName,FNumber",
        "db_tables": ["T_REQ_WRITEOFFSCHEME", "T_REQ_WRITEOFFRELATION"],
        "business_rules": {"类型": "单据"},
    },
}


# ─────────────────────────────────────────────
# 通用工具函数
# ─────────────────────────────────────────────

def _env_cfg(name: str, default: str = "") -> str:
    """统一读取连接配置：优先 ``KINGDEE_<NAME>``，回退 ``KD_<NAME>``。

    用途：统一本包（kingdee-mcp，账号密码登录）与 kingdee-k3cloud（uvx，AppSecret）
    两套环境变量命名（``KINGDEE_*`` / ``KD_*``），让同一份凭据在哪套约定下都能被识别，
    也便于 e2e 测试直接读环境变量而不必依赖 mcp.json。

    注意：仅统一「连接配置」的命名解析，不统一「鉴权方式」——
    kingdee-mcp 始终用账号密码登录（ValidateUser），KD_* 里若只配了 AppSecret 仍无效。
    """
    return os.getenv(f"KINGDEE_{name}") or os.getenv(f"KD_{name}", default)


def _normalize_username(user: str, domain: str, mode: str) -> str:
    """按金蝶「域用户身份」官方规则整理 ValidateUser 的 username 参数。

    官方配置指南（developer.kingdee.com/questions/8316/answers/11816）：
      应用服务器在域   -> 域用户字段可只填「域用户名」；
      应用服务器不在域 -> 域用户字段必须填「域名\\域用户名」；
      登录时用户名需与该字段「完全一致」，密码填域密码。

    因此：
      - password 模式：原样返回，保持既有行为零回归；
      - domain 模式且 user 已含 \\ / @ / /：视为用户已按 K3Cloud 域用户字段填好，原样返回；
      - domain 模式且给了 KINGDEE_DOMAIN：拼成 DOMAIN\\user；
      - domain 模式且未给域名：原样返回（应用服务器在域，可省略域名）。
    """
    if mode != "domain" or not user:
        return user
    if "\\" in user or "@" in user or "/" in user:
        return user
    return f"{domain}\\{user}" if domain else user


def _url(ep_key: str) -> str:
    # 动态读取服务器地址：避免模块 import 时把环境变量定格为全局，
    # 从而抗住测试间 monkeypatch 污染 / 凭据晚注入导致的地址错误。
    base = _env_cfg("SERVER_URL") or SERVER_URL
    return base.rstrip("/") + "/" + _EP[ep_key]


async def _login() -> str:
    """登录金蝶，返回 SessionId，失败抛异常。

    仅支持账号密码登录 ValidateUser(acctID, username, password, lcid)，
    不使用第三方应用授权（LoginByAppSecret）：账号密码登录以真实用户身份执行
    WebAPI，会携带该用户自身的业务权限（含数据权限控制）；应用授权方式不携带
    真实用户权限，报表等依赖数据权限的查询会受应用授权范围限制。
    """
    global _session_id
    # 动态读取凭据：兼容「运行时才注入 KINGDEE_*/KD_* 环境变量」的场景
    # （如 e2e 测试从 mcp.json 加载凭据晚于 server 模块 import），
    # 避免模块级 PASSWORD/ACCT_ID/USERNAME 全局在 import 时被捕获导致登录失败。
    _acct = _env_cfg("ACCT_ID") or ACCT_ID
    _mode = _env_cfg("AUTH_MODE") or AUTH_MODE
    _domain = _env_cfg("DOMAIN") or DOMAIN
    _user = _normalize_username(_env_cfg("USERNAME") or USERNAME, _domain, _mode)
    _password = _env_cfg("PASSWORD") or PASSWORD
    _lcid_raw = _env_cfg("LCID")
    _lcid = int(_lcid_raw) if _lcid_raw else LCID
    if not (_acct and _user and _password):
        raise RuntimeError(
            "未配置 KINGDEE_ACCT_ID / KINGDEE_USERNAME / KINGDEE_PASSWORD（或 KD_* 同名词），无法登录。"
            "本服务仅支持账号密码登录（ValidateUser），请设置金蝶账号的登录凭据。"
        )
    payload = {"parameters": [_acct, _user, _password, _lcid]}
    # 💡 REMEMBER: httpx 0.28+ 默认 HTTP/2，金蝶不支持，必须显式传 http1=True，否则全 502
    async with httpx.AsyncClient(timeout=30, proxy=None,
                                  transport=httpx.AsyncHTTPTransport(http1=True)) as client:
        resp = await client.post(
            _url("login_user"),
            json=payload,
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        data = _safe_json(resp)
        if isinstance(data, dict) and data.get("kd_error"):
            raise RuntimeError(f"金蝶登录失败(非JSON响应): {data.get('message')}")
        if data.get("LoginResultType") != 1:
            msg = data.get("Message", "未知错误")
            hint = ""
            if _mode == "domain" and data.get("LoginResultType") in (0, -1):
                hint = (
                    " [域账号登录排查] ①数据中心是否已启用「域用户身份」认证方式；"
                    "②该用户的「个人信息-域用户」字段是否与 KINGDEE_USERNAME 完全一致；"
                    "③应用服务器能否联系域控（不在域时域名不能省，需写 域名\\用户名）。"
                )
            raise RuntimeError(f"金蝶登录失败: {msg}{hint}")
        _session_id = data["KDSVCSessionId"]
        return _session_id


async def _post(ep_key: str, payload: Any) -> Any:
    """带自动重新登录的 API 调用（用于 Query 等只读操作）"""
    global _session_id
    start_time = time.perf_counter()

    # 报表端点特殊约定：payload = (form_id, inner_dict) 二元组
    if ep_key == "report":
        if isinstance(payload, (tuple, list)) and len(payload) == 2:
            form_id, report_inner = payload
        else:
            # 兼容老写法（对象带 formid 字段）
            form_id = payload.get("formid", "") or payload.get("FormId", "")
            report_inner = payload.get("data", payload)
        if isinstance(report_inner, str):
            report_inner_str = report_inner
        else:
            report_inner_str = json.dumps(report_inner, ensure_ascii=False)
        request_data = {"formid": form_id, "data": report_inner_str}

        # 记录 API 调用日志
        api_params = {
            "ep_key": ep_key,
            "form_id": form_id if form_id else "",
            "payload_keys": ["formid", "data(json)"],
        }

        async def _do_post(session: str) -> httpx.Response:
            # 报表端点（DynamicFormService.GetSysReportData）实测要求 formid 独立成
            # HTTP 表单字段、data 为内层参数的 JSON 字符串（双字段），
            # formid 嵌在 data 里会报"表单标识为空"。
            return await client.post(
                _url(ep_key),
                data={"formid": form_id, "data": report_inner_str},
                headers={
                    "Cookie": f"kdservice-sessionid={session}",
                },
            )

        success = False
        error_msg = ""
        try:
            async with httpx.AsyncClient(timeout=30, proxy=None,
                                          transport=httpx.AsyncHTTPTransport(http1=True)) as client:
                # 没有 session 先登录
                if not _session_id:
                    await _login()

                resp = await _do_post(_session_id)

                # session 过期则重新登录重试一次
                if _is_session_expired(resp):
                    await _login()
                    resp = await _do_post(_session_id)

                resp.raise_for_status()
                success = True
                return _safe_json(resp)
        except Exception as e:
            error_msg = str(e)[:200]
            raise
        finally:
            duration_ms = (time.perf_counter() - start_time) * 1000
            log_tool_usage(
                tool_name=f"api:{ep_key}",
                params=_sanitize_params(api_params),
                duration_ms=duration_ms,
                success=success,
                result_preview="" if success else error_msg,
                error_type=type(e).__name__ if not success and 'e' in dir() else "",
            )

    # Query 的 payload 已是 dict（由 _query_payload 返回）
    # 其他操作的 payload 是 list：[formId, {params}]，需要合并
    if isinstance(payload, list) and len(payload) == 2:
        form_id, params = payload
        request_data = {"FormId": form_id, **params}
    else:
        request_data = payload
        form_id = request_data.get("FormId", "")

    # 记录 API 调用日志
    api_params = {
        "ep_key": ep_key,
        "form_id": form_id if form_id else "",
        "payload_keys": list(request_data.keys()),
    }

    async def _do_post(session: str) -> httpx.Response:
        # 所有 API 都用 form-urlencoded + JSON string 格式
        return await client.post(
            _url(ep_key),
            data={"data": json.dumps(request_data, ensure_ascii=False)},
            headers={
                "Cookie": f"kdservice-sessionid={session}",
            },
        )

    success = False
    error_msg = ""
    try:
        async with httpx.AsyncClient(timeout=30, proxy=None,
                                      transport=httpx.AsyncHTTPTransport(http1=True)) as client:
            # 没有 session 先登录
            if not _session_id:
                await _login()

            resp = await _do_post(_session_id)

            # session 过期则重新登录重试一次
            if _is_session_expired(resp):
                await _login()
                resp = await _do_post(_session_id)

            resp.raise_for_status()
            success = True
            return _safe_json(resp)
    except Exception as e:
        error_msg = str(e)[:200]
        raise
    finally:
        duration_ms = (time.perf_counter() - start_time) * 1000
        # 使用 API 级别的日志记录
        log_tool_usage(
            tool_name=f"api:{ep_key}",
            params=_sanitize_params(api_params),
            duration_ms=duration_ms,
            success=success,
            result_preview="" if success else error_msg,
            error_type=type(e).__name__ if not success and 'e' in dir() else "",
        )


def _normalize_ids(ids: Any, ep_key: str = "") -> str:
    """把 Submit/Audit/Unaudit/Delete 的 Ids 规整成金蝶 WebAPI 要求的字符串形式。

    金蝶云星空 Submit/Audit/Unaudit/Delete 接口的 data.Ids 必须是字符串：
    单个 ``"100"``，多个用英文逗号拼接 ``"100,101,102"``（与 CancelAssign /
    ExecuteOperation 同一约定，见本文件 ``business["Ids"] = ",".join(...)``）。

    历史坑（issue #8）：旧实现遇到 list 时取 ``ids[0]``，把其余 ID **静默丢弃**，
    接口仍返回 ``success: true``，调用方完全无感 —— 用户批量反审核 11 张单据，
    实际只有 1 张生效，另外 10 张原封不动。这类"假成功"比直接报错危险得多。

    Args:
        ids: 单个 ID（str/int）或 ID 列表/元组。
        ep_key: 端点名，仅用于报错信息。

    Returns:
        str: 逗号拼接后的 ID 字符串。

    Raises:
        ValueError: ID 为空（空列表 / 空字符串 / 全是空白），属调用方参数错误，
            必须显式失败，不能悄悄发一个空 Ids 上去。
    """
    if isinstance(ids, (list, tuple, set)):
        parts = [str(x).strip() for x in ids]
    else:
        parts = [str(ids).strip()]

    parts = [p for p in parts if p]
    if not parts:
        raise ValueError(f"{ep_key or '该操作'} 缺少有效的单据 ID（Ids 为空）")

    # 去重但保持原顺序：金蝶对重复 ID 会报错，且调用方通常无意重复提交
    seen, uniq = set(), []
    for p in parts:
        if p not in seen:
            seen.add(p)
            uniq.append(p)

    return ",".join(uniq)


async def _post_raw(ep_key: str, form_id: str, model: dict,
                     need_update_fields: Optional[List[str]] = None,
                     need_return_fields: Optional[List[str]] = None,
                     is_delete_entry: bool = True,
                     op_number: Optional[str] = None) -> Any:
    """带自动重新登录的 raw JSON 调用（用于 Save/View/Submit/Audit/Push/Execute 等写操作）

    Kingdee WebAPI 写接口使用小写 formid + 嵌套 data 对象格式。
    - Save/View/Submit/Audit/Delete: data={"Model": {...}, NeedUpDateFields:[], ...}
    - Push: data={"TargetFormId":"...","Numbers":[...],"RuleId":"..."}  （无 Model 包装）
    - Execute (ExecuteOperation): body={"formid":"...","opNumber":"...","data":"{\"Ids\":...}"}
      —— opNumber 顶层、data 为业务参数 JSON 字符串（QA 严过关 2026-08-07 真机实测格式）
    - CancelAssign: body={"formid":"...","data":"{\"Ids\":...}"}，无需 opNumber
    """
    global _session_id
    start_time = time.perf_counter()

    # 记录 API 调用参数
    api_params = {
        "ep_key": ep_key,
        "form_id": form_id,
        "model_keys": list(model.keys()) if isinstance(model, dict) else [],
    }

    # Push: data 直接放字段，不需要 Model 包装
    # Submit/Audit/Unaudiot/Delete: data 里面直接是 {"Ids": ...}，不需要 Model 包装
    # View: data 里面直接是 {"Id": ...}，不需要 Model 包装
    # Execute (ExecuteOperation): opNumber 顶层，data 只放业务参数（Ids 逗号拼接字符串，勿拆单）
    # CancelAssign: data 直接放业务参数，无需 opNumber
    # Save: 需要 Model 包装
    # 注意：Kingdee WebAPI 中 data 字段始终是 JSON 字符串，不是对象
    if ep_key == "execute":
        # ExecuteOperation：opNumber 顶层、data 为业务参数 JSON 字符串
        if op_number is None:
            raise RuntimeError("execute 端点必须提供 opNumber（操作编码）")
        data_obj = dict(model)
        body_obj = {
            "formid": form_id,
            "opNumber": op_number,
            "data": json.dumps(data_obj, ensure_ascii=False),
        }
    elif ep_key == "cancel_assign":
        # CancelAssign：无需 opNumber
        data_obj = dict(model)
        body_obj = {"formid": form_id, "data": json.dumps(data_obj, ensure_ascii=False)}
    elif ep_key in ("push", "submit", "audit", "unaudit", "delete", "view"):
        data_obj = dict(model)
        # 💡 REMEMBER: Submit/Audit/Unaudit/Delete 的 Ids 必须是字符串，多个用英文逗号拼接
        #    {"Ids":"100"} 或 {"Ids":"100,101,102"}，不能直接传数组。
        if ep_key in ("submit", "audit", "unaudit", "delete") and "Ids" in data_obj:
            data_obj["Ids"] = _normalize_ids(data_obj["Ids"], ep_key=ep_key)
        body_obj = {"formid": form_id, "data": json.dumps(data_obj, ensure_ascii=False)}
    else:
        data_obj = {"Model": model}
        if need_update_fields:
            data_obj["NeedUpDateFields"] = need_update_fields
        if need_return_fields:
            data_obj["NeedReturnFields"] = need_return_fields
        if ep_key == "save":
            data_obj["IsDeleteEntry"] = "true" if is_delete_entry else "false"
            data_obj["IsVerifyBaseDataField"] = "false"
            data_obj["IsAutoSubmitAndAudit"] = "false"
            data_obj["ValidateRepeatJson"] = "false"
        body_obj = {"formid": form_id, "data": json.dumps(data_obj, ensure_ascii=False)}

    # Kingdee WebAPI 格式（raw JSON body）：
    #   {"formid": "...", "data": "{\"Model\":{...}}"}  （execute 额外带顶层 opNumber）
    # 💡 REMEMBER: data 字段是 JSON 字符串，只需一次 json.dumps；双重 dumps 会导致 API 报 502 或参数错误
    body_str = json.dumps(body_obj, ensure_ascii=False)

    success = False
    error_msg = ""
    try:
        async with httpx.AsyncClient(timeout=30, proxy=None,
                                      transport=httpx.AsyncHTTPTransport(http1=True)) as client:
            if not _session_id:
                await _login()

            resp = await client.post(
                _url(ep_key),
                content=body_str.encode("utf-8"),
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "Cookie": f"kdservice-sessionid={_session_id}",
                },
            )

            if _is_session_expired(resp):
                await _login()
                resp = await client.post(
                    _url(ep_key),
                    content=body_str.encode("utf-8"),
                    headers={
                        "Content-Type": "application/json; charset=utf-8",
                        "Cookie": f"kdservice-sessionid={_session_id}",
                    },
                )

            resp.raise_for_status()
            success = True
            return _safe_json(resp)
    except Exception as e:
        error_msg = str(e)[:200]
        raise
    finally:
        duration_ms = (time.perf_counter() - start_time) * 1000
        log_tool_usage(
            tool_name=f"api:{ep_key}",
            params=_sanitize_params(api_params),
            duration_ms=duration_ms,
            success=success,
            result_preview="" if success else error_msg,
            error_type=type(e).__name__ if not success and 'e' in dir() else "",
        )


def _rows(result: Any) -> list:
    """从 API 返回中提取数据行"""
    if isinstance(result, list):
        return result
    return result.get("Result", result.get("data", []))


# SQL LIKE 模式转义，防止通配符注入
def _escape_sql_like(value: str) -> str:
    return value.replace("'", "''").replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")


# Session 并发登录锁，防止多协程同时触发 _login()
_session_lock: asyncio.Lock = None  # 在第一次事件循环启动后惰性初始化

def _get_session_lock() -> asyncio.Lock:
    global _session_lock
    if _session_lock is None:
        _session_lock = asyncio.Lock()
    return _session_lock


def _safe_json(resp) -> Any:
    """安全解析金蝶 WebAPI 返回。

    金蝶在业务异常（如报表过滤参数为空导致未处理异常）时，HTTP 状态码仍为 200，
    但响应正文是纯文本（形如 ``response_error: 发生时间... 错误信息...``），并非 JSON。
    若直接 ``resp.json()`` 会抛 ``JSONDecodeError``，把真实报错掩盖成误导性信息。
    这里兜底：解析失败则包成错误结构原样返回，便于上层/调用方排查真实原因。
    """
    try:
        return resp.json()
    except (json.JSONDecodeError, ValueError):
        return {
            "kd_error": True,
            "http_status": getattr(resp, "status_code", 0),
            "message": (resp.text or "").strip()[:2000],
        }


def _fmt(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


# ─────────────────────────────────────────────
# SQL Server 探查工具（可选功能）
# ─────────────────────────────────────────────

def _sql_connect():
    """建立 SQL Server 连接"""
    try:
        import pyodbc
    except ImportError:
        raise RuntimeError(
            "pyodbc 未安装，请运行：pip install pyodbc\n"
            "SQL Server 探查功能需要 pyodbc 驱动。"
        )
    if not _SQL_ENABLED:
        raise RuntimeError(
            "SQL Server 未配置。请设置以下环境变量：\n"
            "MCP_SQLSERVER_HOST / MCP_SQLSERVER_USER / MCP_SQLSERVER_PASSWORD / MCP_SQLSERVER_DATABASE"
        )
    driver = os.getenv("MCP_SQLSERVER_DRIVER", "ODBC Driver 17 for SQL Server")
    conn_str = (
        f"DRIVER={{{driver}}};"
        f"SERVER={_SQL_HOST},{_SQL_PORT};"
        f"DATABASE={_SQL_DATABASE};"
        f"UID={_SQL_USER};PWD={_SQL_PASSWORD};"
        "TrustServerCertificate=yes;"
    )
    return pyodbc.connect(conn_str, timeout=10)


def _sql_rows(conn, query: str) -> List[dict]:
    """执行只读查询，返回行列表（字典格式）"""
    cursor = conn.cursor()
    cursor.execute(query)
    columns = [col[0] for col in cursor.description]
    rows = []
    for row in cursor.fetchall():
        rows.append(dict(zip(columns, row)))
    cursor.close()
    return rows


# ─────────────────────────────────────────────
# SQL Server 探查工具模型
# ─────────────────────────────────────────────

class SqlSearchInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    pattern: str = Field(default="", description="搜索关键字（表名/列名），支持模糊匹配，如 'purchase'、'supplier'")
    limit: int = Field(default=20, ge=1, le=200, description="最大返回条数")


class SqlDescribeInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    table_name: str = Field(..., description="表名（不含 Schema 前缀），如 't_PUR_PurchaseOrder'")


class MetadataCandidateInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(default="", description="金蝶 form_id，如 'PUR_PurchaseOrder'、'BD_Material'，留空则返回所有候选映射")
    limit: int = Field(default=20, ge=1, le=200, description="最大返回条数")


@mcp.tool(
    name="kingdee_discover_tables",
    annotations={"title": "搜索数据库表", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": True}
)
async def kingdee_discover_tables(params: SqlSearchInput) -> str:
    """搜索 SQL Server 中包含关键字的表名（仅查系统目录，不读业务数据）。

    适用场景：
    - 想知道"采购"相关的表有哪些
    - 快速定位业务表名，不记得确切名称时
    - 配合 kingdee_discover_columns 一起使用，先找表再看字段

    搜索范围：SQL Server 系统目录（information_schema.TABLES / sys.tables）

    Returns:
        str: 表名列表，含表名、类型、创建时间
    """
    if not params.pattern:
        return _fmt({
            "tip": "请提供搜索关键字，如 pattern='purchase' 或 pattern='供应商'"
        })

    try:
        conn = _sql_connect()
        try:
            rows = _sql_rows(conn, f"""
                SELECT TABLE_NAME, TABLE_TYPE
                FROM INFORMATION_SCHEMA.TABLES
                WHERE TABLE_SCHEMA = '{_SQL_SCHEMA}'
                  AND TABLE_TYPE = 'BASE TABLE'
                  AND (TABLE_NAME LIKE '%{params.pattern}%'
                       OR TABLE_NAME LIKE '%{params.pattern.upper()}%')
                ORDER BY TABLE_NAME
                OFFSET 0 ROWS FETCH NEXT {params.limit} ROWS ONLY
            """)
            return _fmt({
                "pattern": params.pattern,
                "schema": _SQL_SCHEMA,
                "database": _SQL_DATABASE,
                "count": len(rows),
                "tables": rows
            })
        finally:
            conn.close()
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_discover_columns",
    annotations={"title": "搜索数据库字段", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": True}
)
async def kingdee_discover_columns(params: SqlSearchInput) -> str:
    """按关键字搜索 SQL Server 中的列名（仅查系统目录，不读业务数据）。

    适用场景：
    - 想找一个"供应商编码"字段在哪些表里
    - 接口映射时，确认某个字段在数据库里的实际名称
    - 快速验证 Kingdee API 字段和数据库字段的对应关系

    Returns:
        str: 列名搜索结果，含表名、列名、数据类型、是否可空
    """
    if not params.pattern:
        return _fmt({
            "tip": "请提供搜索关键字，如 pattern='supplier' 或 pattern='金额'"
        })

    try:
        conn = _sql_connect()
        try:
            rows = _sql_rows(conn, f"""
                SELECT
                    c.TABLE_NAME,
                    c.COLUMN_NAME,
                    c.DATA_TYPE,
                    c.CHARACTER_MAXIMUM_LENGTH,
                    c.IS_NULLABLE,
                    c.COLUMN_DEFAULT,
                    c.ORDINAL_POSITION
                FROM INFORMATION_SCHEMA.COLUMNS c
                JOIN INFORMATION_SCHEMA.TABLES t
                  ON c.TABLE_SCHEMA = t.TABLE_SCHEMA
                 AND c.TABLE_NAME = t.TABLE_NAME
                 AND t.TABLE_TYPE = 'BASE TABLE'
                WHERE c.TABLE_SCHEMA = '{_SQL_SCHEMA}'
                  AND (c.COLUMN_NAME LIKE '%{params.pattern}%'
                       OR c.COLUMN_NAME LIKE '%{params.pattern.upper()}%')
                ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION
                OFFSET 0 ROWS FETCH NEXT {params.limit} ROWS ONLY
            """)
            return _fmt({
                "pattern": params.pattern,
                "schema": _SQL_SCHEMA,
                "database": _SQL_DATABASE,
                "count": len(rows),
                "columns": rows
            })
        finally:
            conn.close()
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_describe_table",
    annotations={"title": "查看表结构", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": True}
)
async def kingdee_describe_table(params: SqlDescribeInput) -> str:
    """查看指定表的完整结构（列名、类型、可空、默认值）。

    适用场景：
    - 知道表名，想了解完整字段列表
    - 写 SQL 或做数据建模前，查看表结构
    - 确认 Kingdee API 返回的字段在数据库里的实际类型

    已知金蝶常用表名前缀：
    - t_PUR_：采购相关（t_PUR_PurchaseOrder 采购订单）
    - t_SAL_：销售相关（t_SAL_SaleOrder 销售订单）
    - t_STK_：库存相关（t_STK_InStock 入库单）
    - t_BD_：基础资料（t_BD_Material 物料、t_BD_Supplier 供应商）

    Returns:
        str: 表结构详情
    """
    try:
        conn = _sql_connect()
        try:
            rows = _sql_rows(conn, f"""
                SELECT
                    c.COLUMN_NAME,
                    c.DATA_TYPE,
                    c.CHARACTER_MAXIMUM_LENGTH,
                    c.NUMERIC_PRECISION,
                    c.NUMERIC_SCALE,
                    c.IS_NULLABLE,
                    c.COLUMN_DEFAULT,
                    c.ORDINAL_POSITION,
                    pk.COLUMN_NAME AS IS_PRIMARY_KEY,
                    fk.REFERENCED_TABLE_NAME,
                    fk.REFERENCED_COLUMN_NAME
                FROM INFORMATION_SCHEMA.COLUMNS c
                LEFT JOIN (
                    SELECT cu.TABLE_SCHEMA, cu.TABLE_NAME, cu.COLUMN_NAME
                    FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc
                    JOIN INFORMATION_SCHEMA.CONSTRAINT_COLUMN_USAGE cu
                      ON tc.CONSTRAINT_NAME = cu.CONSTRAINT_NAME
                    WHERE tc.CONSTRAINT_TYPE = 'PRIMARY KEY'
                      AND cu.TABLE_SCHEMA = '{_SQL_SCHEMA}'
                ) pk ON pk.TABLE_SCHEMA = c.TABLE_SCHEMA
                   AND pk.TABLE_NAME = c.TABLE_NAME
                   AND pk.COLUMN_NAME = c.COLUMN_NAME
                LEFT JOIN (
                    SELECT
                        kcu.TABLE_SCHEMA, kcu.TABLE_NAME, kcu.COLUMN_NAME,
                        kcu2.TABLE_NAME AS REFERENCED_TABLE_NAME,
                        kcu2.COLUMN_NAME AS REFERENCED_COLUMN_NAME
                    FROM INFORMATION_SCHEMA.REFERENTIAL_CONSTRAINTS rc
                    JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu
                      ON rc.CONSTRAINT_NAME = kcu.CONSTRAINT_NAME
                    JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu2
                      ON rc.UNIQUE_CONSTRAINT_NAME = kcu2.CONSTRAINT_NAME
                    WHERE kcu.TABLE_SCHEMA = '{_SQL_SCHEMA}'
                ) fk ON fk.TABLE_SCHEMA = c.TABLE_SCHEMA
                   AND fk.TABLE_NAME = c.TABLE_NAME
                   AND fk.COLUMN_NAME = c.COLUMN_NAME
                WHERE c.TABLE_SCHEMA = '{_SQL_SCHEMA}'
                  AND c.TABLE_NAME = '{params.table_name}'
                ORDER BY c.ORDINAL_POSITION
            """)
            if not rows:
                return _fmt({"error": f"表 '{params.table_name}' 不存在或无权访问。"})

            return _fmt({
                "table": params.table_name,
                "schema": _SQL_SCHEMA,
                "database": _SQL_DATABASE,
                "count": len(rows),
                "columns": rows
            })
        finally:
            conn.close()
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_discover_metadata_candidates",
    annotations={"title": "金蝶元数据候选发现", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": True}
)
async def kingdee_discover_metadata_candidates(params: MetadataCandidateInput) -> str:
    """发现金蝶数据库中与指定 form_id 或 form_id 前缀对应的表。

    这是面向金蝶/K3 场景的辅助工具：根据 form_id 推测对应的数据库表名。

    form_id → 表名对应规律：
    - PUR_PurchaseOrder  → t_PUR_PurchaseOrder（采购订单）
    - SAL_SaleOrder     → t_SAL_SaleOrder（销售订单）
    - STK_InStock       → t_STK_InStock（入库单）
    - BD_Material       → t_BD_Material（物料）
    - BD_Supplier       → t_BD_Supplier（供应商）
    - BD_Customer       → t_BD_Customer（客户）

    适用场景：
    - 想知道某个 form_id 对应数据库里哪张表
    - 想探索某类单据的所有关联表（如采购全流程：订单→收料→入库）
    - 理解金蝶 form_id 和数据库表名的映射关系

    Returns:
        str: form_id 与表名的候选映射列表
    """
    # 从 FORM_CATALOG 中自动提取 form_id → (主表, [分录表]) 的映射
    candidates: list[tuple[str, str, str]] = []
    for fid, info in FORM_CATALOG.items():
        tables = info.get("db_tables", ())
        if tables:
            main_table = tables[0]
            name = info.get("name", fid)
            candidates.append((fid, main_table, name))

    try:
        conn = _sql_connect()
        try:
            # 按 form_id 过滤（如指定了）
            if params.form_id:
                filtered: list[tuple[str, str, str]] = [
                    (fid, tbl, name) for fid, tbl, name in candidates
                    if params.form_id.lower() in fid.lower()
                ]
            else:
                filtered = candidates

            filtered = filtered[:params.limit]

            # 检查哪些表真实存在（同时查询主表和分录表）
            results = []
            for form_id, table_name, description in filtered:
                rows = _sql_rows(conn, f"""
                    SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES
                    WHERE TABLE_SCHEMA = '{_SQL_SCHEMA}'
                      AND TABLE_NAME = '{table_name}'
                      AND TABLE_TYPE = 'BASE TABLE'
                """)
                # 同时列出该表单的所有关联表
                info = FORM_CATALOG.get(form_id, {})
                all_tables = info.get("db_tables", ())
                table_exists = {t: False for t in all_tables}
                if rows:
                    table_exists[table_name] = True
                # 查询分录表
                for t in all_tables[1:]:
                    r = _sql_rows(conn, f"""
                        SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES
                        WHERE TABLE_SCHEMA = '{_SQL_SCHEMA}'
                          AND TABLE_NAME = '{t}'
                          AND TABLE_TYPE = 'BASE TABLE'
                    """)
                    if r:
                        table_exists[t] = True
                exists_list = [t for t, e in table_exists.items() if e]
                results.append({
                    "form_id": form_id,
                    "table_name": table_name,
                    "description": description,
                    "exists": len(rows) > 0,
                    "db_tables": all_tables,
                    "exists_tables": exists_list,
                    "has_all_tables": set(exists_list) == set(all_tables),
                    "suggestion": (
                        f"调用 kingdee_describe_table(table_name='{table_name}') 查看表结构"
                        if rows else f"表 '{table_name}' 不存在，可能使用不同命名规则"
                    ),
                })

            return _fmt({
                "form_id_filter": params.form_id or "(全部)",
                "schema": _SQL_SCHEMA,
                "database": _SQL_DATABASE,
                "count": len(results),
                "tip": "exists_tables=数据库中存在的表；has_all_tables=true 表示主表和分录表均存在",
                "results": results
            })
        finally:
            conn.close()
    except Exception as e:
        return _err(e)


def _query_payload(form_id: str, field_keys: str, filter_string: str,
                   order_string: str, start_row: int, limit: int) -> dict:
    """Query API 请求数据（dict 格式，_post 会直接作为 JSON body 发送）"""
    return {
        "FormId": form_id,
        "FieldKeys": field_keys,
        "FilterString": filter_string,
        "OrderString": order_string,
        "StartRow": start_row,
        "Limit": limit,
    }


# ─────────────────────────────────────────────
# 「无 FID 视图」基础资料兼容层（closes #28）
# ─────────────────────────────────────────────
# 现象：查 BD_Currency / BD_AccountBook / BD_VOUCHERGROUP / BD_RateType 等基础资料时，
#       服务端返回「列名 'FID' 无效。」，即使 FieldKeys 里没写 FID 也报。
# 根因：这些基础资料的查询视图（如 V_BD_CURRENCY）没有 FID 列（主键是 FCURRENCYID 之类），
#       而 ExecuteBillQuery 会把 FieldKeys / **OrderString** 原样拼进 SQL。
#       QueryInput.order_string 默认值是 "FID DESC" —— 用户没传排序时它照样注入 FID，
#       所以「不含 FID 的 field_keys 仍然报错」。这是本包的默认值问题，不是金蝶硬限制。
# 策略：① 已知名单先降级（不发 FID）；② 未知表单撞上该错误则自动去 FID 重试一次，
#       并把它记进运行时名单，同一进程后续直接走降级路径；③ 仍失败则给人话提示。

NO_FID_FORMS: frozenset = frozenset({
    "BD_CURRENCY",        # 币别
    "BD_ACCOUNTBOOK",     # 账簿
    "BD_VOUCHERGROUP",    # 凭证字
    "BD_RATETYPE",        # 汇率类型
    "BD_PERIOD",          # 会计期间
    "BD_ACCOUNTTABLE",    # 科目表
    "BD_SETTLETYPE",      # 结算方式
    "BD_TAXRATE",         # 税率（部分版本视图无 FID）
})

# 运行时学到的无 FID 表单（撞过一次错就记住，避免每次都白跑一趟）
_LEARNED_NO_FID_FORMS: set = set()

_NO_FID_ERR_PATTERNS = ("列名 'FID' 无效", "列名\"FID\"无效", "invalid column name 'fid'")


def _form_lacks_fid(form_id: str) -> bool:
    key = (form_id or "").strip().upper()
    return key in NO_FID_FORMS or key in _LEARNED_NO_FID_FORMS


def _strip_fid(field_keys: str, order_string: str) -> tuple:
    """把 FieldKeys / OrderString 里的裸 FID 去掉。

    只去裸 FID，`FSupplierId.FNumber`、`FIDX` 这类带前后缀的字段保持原样。
    OrderString 去空后回退 FNumber ASC（基础资料一定有 FNumber），空排序部分环境会报错。
    """
    fk = ",".join(
        f for f in (p.strip() for p in (field_keys or "").split(","))
        if f and f.upper() != "FID"
    )
    od_parts = []
    for seg in (order_string or "").split(","):
        seg = seg.strip()
        if not seg:
            continue
        if seg.split()[0].upper() == "FID":
            continue
        od_parts.append(seg)
    od = ", ".join(od_parts)
    return (fk or "FNumber,FName"), (od or "FNumber ASC")


def _is_no_fid_error(result: Any) -> bool:
    """判断查询响应是不是「列名 FID 无效」这一类错误。

    金蝶查询接口出错时既可能返回 dict（Result.ResponseStatus.Errors），
    也可能返回 list 包一层，所以文本兜底匹配，避免结构变动漏判。
    但正常查询返回的是几十行业务数据，全量序列化去搜字符串太浪费 ——
    先用 `_looks_like_error` 便宜地筛一遍，只有像错误的响应才进文本匹配。
    """
    if not _looks_like_error(result):
        return False
    try:
        blob = json.dumps(result, ensure_ascii=False).lower()
    except Exception:
        blob = str(result).lower()
    return any(p.lower() in blob for p in _NO_FID_ERR_PATTERNS)


def _looks_like_error(result: Any) -> bool:
    """便宜的预筛：正常查询返回行数组，出错才带 ResponseStatus / Errors。"""
    if isinstance(result, dict):
        rs = result.get("Result", result)
        if isinstance(rs, dict):
            return bool(rs.get("ResponseStatus") or rs.get("Errors")) \
                or not rs.get("IsSuccess", True)
        return False
    if isinstance(result, list) and result and isinstance(result[0], dict):
        # 金蝶偶尔把错误包成 [{"Result": {"ResponseStatus": ...}}]
        return any(k in result[0] for k in ("Result", "ResponseStatus", "Errors"))
    return False


async def _post_query(form_id: str, field_keys: str, filter_string: str,
                      order_string: str, start_row: int, limit: int) -> tuple:
    """查询单据/基础资料，自动兼容「无 FID 视图」表单。

    Returns:
        tuple: (result, notice)，notice 为降级说明（无降级时为空串）
    """
    notice = ""
    fk, od = field_keys, order_string
    if _form_lacks_fid(form_id):
        fk, od = _strip_fid(field_keys, order_string)
        notice = f"{form_id} 的查询视图没有 FID 列，已自动去掉 FID 字段与 FID 排序。"

    result = await _post("query", _query_payload(form_id, fk, filter_string,
                                                 od, start_row, limit))

    # 未知表单撞上该错误 → 学习 + 去 FID 重试一次
    if not notice and _is_no_fid_error(result):
        _LEARNED_NO_FID_FORMS.add((form_id or "").strip().upper())
        fk, od = _strip_fid(field_keys, order_string)
        result = await _post("query", _query_payload(form_id, fk, filter_string,
                                                     od, start_row, limit))
        notice = f"{form_id} 的查询视图没有 FID 列，已自动去掉 FID 后重试。"

    if _is_no_fid_error(result):
        notice = (f"{form_id} 该基础资料不支持自动查询（查询视图缺主键列）。"
                  f"请在金蝶界面查到它的 FNumber 后手动填入，"
                  f"或用 kingdee_get_fields 确认可用字段。")
    return result, notice


# ─────────────────────────────────────────────
# Pydantic 输入模型
# ─────────────────────────────────────────────

class QueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(..., description="单据类型标识，如 PUR_PurchaseOrder、SAL_SaleOrder、STK_InStock 等")
    filter_string: str = Field(default="", description="过滤条件，如 \"FDocumentStatus='C'\"")
    field_keys: str = Field(default="FID,FBillNo,FDate,FDocumentStatus", description="返回字段，逗号分隔")
    order_string: str = Field(default="FID DESC", description="排序条件")
    start_row: int = Field(default=0, ge=0, description="分页起始行（从0开始）")
    limit: int = Field(default=20, ge=1, le=100, description="每页条数，最大100")


class ViewInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(..., description="单据类型标识")
    bill_id: str = Field(..., description="单据内码 FID")
    mode: str = Field(
        default="summary",
        description="返回模式: summary(精简,关联字段只保留 Id/Number/Name) | full(完整原始数据)",
    )


class SaveInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(..., description="单据类型，如 PUR_PurchaseOrder / SAL_SaleOrder")
    model: dict = Field(..., description="单据数据包 JSON，新建不传FID，修改必须传FID")
    need_update_fields: List[str] = Field(default_factory=list, description="修改时指定要更新的字段列表")
    is_delete_entry: bool = Field(default=True, description="是否删除未传内码的分录，修改时建议设为 false")


class VoucherEntryInput(BaseModel):
    """凭证分录的友好描述（业务语言，不含任何金蝶内部字段名）。"""
    account: str = Field(..., description="科目 FNumber，如 '1601'")
    explanation: str = Field(default="", description="摘要")
    debit: float = Field(default=0.0, description="借方金额（与 credit 二选一）")
    credit: float = Field(default=0.0, description="贷方金额（与 debit 二选一）")
    currency: str = Field(default="PRE001", description="币别 FNumber")
    exchange_rate_type: str = Field(default="HLTX01_SYS", description="汇率类型 FNumber")
    exchange_rate: float = Field(default=1.0, description="汇率")
    dimensions: dict = Field(
        default_factory=dict,
        description="核算维度（业务语义，三选一）："
                    "{'supplier':'供应商A'} 维度类型+业务名/编码(MCP自动解析Flex位与FID) / "
                    "{'supplier':123} 维度类型+已知FID / "
                    "{'Flex4':123} 已是Flex位+FID(跳过动态解析)；"
                    "自由科目（无维度要求）传 {} 或不传即可",
    )


class CreateVoucherInput(BaseModel):
    """kingdee_create_voucher 的入参：只描述业务，由 MCP 生成正确的金蝶 Save JSON。"""
    entries: list = Field(..., min_length=1, description="至少一条分录（VoucherEntryInput）")
    book: str = Field(default="001", description="账簿 FNumber")
    org: str = Field(default="100", description="组织 FNumber")
    voucher_group: str = Field(default="PRE001", description="凭证字 FNumber")
    voucher_group_no: str = Field(default="18", description="凭证号段")
    doc_date: str = Field(..., description="业务日期 YYYY-MM-DD[...]，用于推导会计期间（须为打开期间）")
    year: Optional[int] = Field(default=None, description="会计年（覆盖推导值）")
    period: Optional[int] = Field(default=None, description="会计期（覆盖推导值）")
    status: str = Field(default="Z", description="单据状态，默认 Z=创建/未审核（可删改）")
    currency: str = Field(default="PRE001", description="本位币 FNumber")


class BillIdsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(..., description="单据类型标识")
    bill_ids: List[str] = Field(..., description="单据内码 FID 列表", min_length=1)


# A per-call MCP limit, not a Kingdee server limit. Larger files use chunks.
_ATTACHMENT_CHUNK_BYTES = 4 * 1024 * 1024
_ATTACHMENT_BASE64_LENGTH = 4 * ((_ATTACHMENT_CHUNK_BYTES + 2) // 3)


class AttachmentUploadInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(..., min_length=1, description="单据表单标识，例如 PUR_PurchaseOrder")
    bill_id: str = Field(..., min_length=1, description="已存在单据的内码，对应 InterId")
    bill_no: str = Field(..., min_length=1, description="单据编号，对应 BillNO")
    file_name: str = Field(..., min_length=1, description="含扩展名的文件名，不是本地文件路径")
    send_byte: str = Field(
        ..., max_length=_ATTACHMENT_BASE64_LENGTH,
        description="当前分块的标准 Base64 字符串，对应 SendByte；解码后最多 4 MiB，不含 data: 前缀",
    )
    is_last: bool = Field(default=True, strict=True, description="是否最后一块；单次上传为 true")
    file_id: Optional[str] = Field(default=None, min_length=1, description="续传必填首次上传返回的 FileId；首次不填")
    entry_key: Optional[str] = Field(default=None, min_length=1, description="分录附件的单据体标识，对应 Entrykey")
    entry_id: Optional[str] = Field(default=None, min_length=1, description="分录内码，对应 EntryinterId；表头不填或 -1")
    alias_file_name: Optional[str] = Field(default=None, description="附件别名，对应 AliasFileName")

    @field_validator("send_byte")
    @classmethod
    def validate_base64(cls, value: str) -> str:
        try:
            decoded = base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("send_byte 必须是标准 Base64 字符串") from None
        if len(decoded) > _ATTACHMENT_CHUNK_BYTES:
            raise ValueError("单块附件不能超过 4 MiB，请分块上传")
        return value

    @model_validator(mode="after")
    def validate_entry(self):
        if self.entry_key:
            if self.entry_id in (None, "-1", "0"):
                raise ValueError("分录附件必须同时提供 entry_key 和有效 entry_id")
        elif self.entry_id not in (None, "-1"):
            raise ValueError("指定分录 entry_id 时必须提供 entry_key")
        return self


class AttachmentDownloadInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    file_id: str = Field(..., min_length=1, description="上传返回的 FileId，不是附件内码 SuccessEntitys.Id")
    start_index: int = Field(default=0, ge=0, strict=True, description="首次为 0；续传使用上次响应的 StartIndex")


def _attachment_body(result: Any) -> dict:
    body = result.get("Result", result) if isinstance(result, dict) else None
    if not isinstance(body, dict) or not isinstance(body.get("ResponseStatus"), dict):
        raise ValueError("附件接口响应缺少 ResponseStatus，无法确认操作结果")
    if type(body["ResponseStatus"].get("IsSuccess")) is not bool:
        raise ValueError("附件接口响应缺少有效 IsSuccess，无法确认操作结果")
    return body


async def _post_attachment(ep_key: str, payload: dict) -> Any:
    """V6.0 单个 data 字符串参数；不使用 Save 的 formid/Model 包装。"""
    global _session_id
    started = time.perf_counter()
    success = False
    error_type = ""
    try:
        timeout_seconds = float(os.getenv("KINGDEE_ATTACHMENT_TIMEOUT", "120"))
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("KINGDEE_ATTACHMENT_TIMEOUT 必须为有限正数（秒）")
        if not _session_id:
            async with _get_session_lock():
                if not _session_id:
                    await _login()
        # 💡 REMEMBER: 附件 HTTP 请求必须使用 {"data": JSON字符串}；V6.0 示例的参数数组不能直接作为 HTTP 请求体，否则服务端反序列化失败。
        parameters = {"data": json.dumps(payload, ensure_ascii=False)}
        # 💡 REMEMBER: 大文件最后一块触发文件服务器存储，实测耗时约 76 秒；附件传输默认等待 120 秒，连接超时仍为 30 秒。
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds, connect=30), proxy=None,
                                    transport=httpx.AsyncHTTPTransport(http1=True)) as client:
            for attempt in range(2):
                session = _session_id
                resp = await client.post(
                    _url(ep_key), json=parameters,
                    headers={"Cookie": f"kdservice-sessionid={session}"},
                )
                # Only an explicit HTTP 401 is safe to replay for uploads.
                # Never scan attachment names/content for session-related words.
                if resp.status_code == 401 and attempt == 0:
                    async with _get_session_lock():
                        if _session_id == session:
                            await _login()
                    continue
                resp.raise_for_status()
                result = _safe_json(resp)
                success = _attachment_body(result)["ResponseStatus"]["IsSuccess"]
                if not success:
                    error_type = "KingdeeBusinessError"
                return result
    except Exception as exc:
        error_type = type(exc).__name__
        raise
    finally:
        # No file bytes, filenames, FileId, server response or exception text in logs.
        try:
            log_tool_usage(f"api:{ep_key}", {}, (time.perf_counter() - started) * 1000,
                           success, error_type=error_type)
        except Exception:
            pass  # Logging must not hide a successful upload and encourage a duplicate.


def _attachment_result(result: Any, op: str) -> tuple[dict, dict]:
    body = _attachment_body(result)
    status = body["ResponseStatus"]
    out = {"op": op, "success": status["IsSuccess"], "response_status": status}
    if body.get("Message"):
        out["message"] = body["Message"]
    if not out["success"]:
        out["errors"] = _parse_kingdee_errors(result) or [
            {"message": body.get("Message") or "附件操作失败，请检查单据及附件权限"}
        ]
        # Keep a returned FileId for manual recovery, but never auto-resume failures.
        if body.get("FileId"):
            out["file_id"] = body["FileId"]
    return out, body


def _attachment_exception(exc: Exception, op: str) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        message = f"附件接口 HTTP {exc.response.status_code}"
    elif isinstance(exc, httpx.RequestError):
        message = f"附件接口网络异常 ({type(exc).__name__})"
    else:
        message = f"附件接口调用或响应校验失败 ({type(exc).__name__})"
    out = {"op": op, "success": False, "errors": [{"message": message}]}
    if op == "upload_attachment":
        out["outcome_unknown"] = True
        out["recovery_hint"] = (
            "无法确认当前块是否已上传；先在金蝶核对附件及 FileId，勿自动重传或重新创建附件。"
        )
    return _fmt(out)


@mcp.tool(
    name="kingdee_upload_attachment",
    annotations={"title": "上传单据附件", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False},
)
async def kingdee_upload_attachment(params: AttachmentUploadInput) -> str:
    """按 WebAPI V6.0 上传一块附件并绑定已存在的单据（表头或分录）。

    直接传 Base64，不读取服务器本地文件。单块最多 4 MiB。
    多块上传须按顺序调用，保持单据/分录/文件名一致，后续块传首次返回的 file_id，
    只有最后一块 is_last=true。上传完成不触发单据提交或审核。
    success=true 且 next_action=null 才表示全部上传完成；失败或结果未知时不要自动重传。
    """
    payload = {
        "FileName": params.file_name, "FormId": params.form_id, "InterId": params.bill_id,
        "BillNO": params.bill_no, "IsLast": params.is_last, "SendByte": params.send_byte,
    }
    for key, value in (("FileId", params.file_id), ("Entrykey", params.entry_key),
                       ("EntryinterId", params.entry_id), ("AliasFileName", params.alias_file_name)):
        if value is not None:
            payload[key] = value
    try:
        result = await _post_attachment("attachment_upload", payload)
        out, body = _attachment_result(result, "upload_attachment")
        if out["success"]:
            file_id = body.get("FileId")
            if not isinstance(file_id, str) or not file_id.strip():
                raise ValueError("附件上传响应缺少 FileId")
            out.update(file_id=file_id, is_last=params.is_last,
                       attachment_ids=[entity["Id"] for entity in body["ResponseStatus"].get("SuccessEntitys", [])
                                       if isinstance(entity, dict) and entity.get("Id") is not None],
                       next_action=None if params.is_last else "upload_attachment")
            if not params.is_last:
                out["next_action_desc"] = "按顺序上传下一块，携带 file_id，最后一块设置 is_last=true"
        return _fmt(out)
    except Exception as exc:
        return _attachment_exception(exc, "upload_attachment")


@mcp.tool(
    name="kingdee_download_attachment",
    annotations={"title": "下载单据附件", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False},
)
async def kingdee_download_attachment(params: AttachmentDownloadInput) -> str:
    """按 WebAPI V6.0 下载一块附件，返回 Base64 file_part，不写服务器本地文件。

    file_id 使用上传返回的 FileId，不是附件内码 attachment_ids。
    首次 start_index=0；is_last=false 时用返回的 start_index 继续下载，直到 next_action=null。
    每块分别 Base64 解码后按顺序拼接字节，不要直接拼接 Base64 字符串。
    """
    try:
        result = await _post_attachment("attachment_download", {
            "FileId": params.file_id, "StartIndex": params.start_index,
        })
        out, body = _attachment_result(result, "download_attachment")
        if out["success"]:
            is_last, start_index = body.get("IsLast"), body.get("StartIndex")
            if type(is_last) is not bool or type(start_index) is not int or start_index < 0:
                raise ValueError("附件下载响应缺少有效 IsLast/StartIndex")
            if not is_last and start_index <= params.start_index:
                raise ValueError("下载续传位置未前进，停止以避免无限循环")
            part, file_size, file_name = body.get("FilePart"), body.get("FileSize"), body.get("FileName")
            if not isinstance(part, str) or type(file_size) is not int or file_size < 0:
                raise ValueError("附件下载响应缺少有效 FilePart/FileSize")
            if not isinstance(file_name, str) or not file_name:
                raise ValueError("附件下载响应缺少 FileName")
            base64.b64decode(part, validate=True)
            out.update(file_id=params.file_id, file_name=file_name, file_size=file_size,
                       file_part=part, start_index=start_index, is_last=is_last,
                       next_action=None if is_last else "download_attachment")
            if not is_last:
                out["next_action_desc"] = "使用本次返回的 start_index 下载下一块，分别解码后拼接字节"
        return _fmt(out)
    except Exception as exc:
        return _attachment_exception(exc, "download_attachment")


class PurchaseOrderProgressInput(BaseModel):
    """采购订单行明细/执行进度查询的输入模型。"""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(
        default="FDocumentStatus='C'",
        description="过滤条件，默认只查已审核单据，如 \"FSupplierId.FNumber='S001'\""
    )
    start_row: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class MaterialQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(default="", description="过滤条件，如 \"FNumber like 'HG%'\"")
    field_keys: str = Field(
        default="FMaterialId,FNumber,FName,FSpecification,FMaterialGroup.FName",
        description="返回字段（如需单位用 FBaseUnitId.FName）"
    )
    start_row: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class PartnerQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    partner_type: str = Field(..., description="BD_Customer（客户）或 BD_Supplier（供应商）")
    filter_string: str = Field(default="", description="过滤条件")
    field_keys: str = Field(
        default="FNumber,FName,FShortName,FContact,FPhone,FDocumentStatus",
        description="返回字段（如需主键 FID，客户用 FCustId、供应商用 FSupplierId）"
    )
    start_row: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class InventoryQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(default="FBaseQty>0", description="过滤条件，默认只取有库存的记录")
    field_keys: str = Field(
        default="FMaterialId.FNumber,FMaterialId.FName,FStockId.FName,FBaseQty,FBaseUnitId.FName",
        description="返回字段"
    )
    start_row: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class ReceiptQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(
        default="FDocumentStatus='C'",
        description=(
            "过滤条件，默认只查已审核应收单。"
            "示例："
            "\"FDATE>='2026-01-01' and FDATE<='2026-01-31'\"（指定月份）、"
            "\"FCUSTOMERID.FNumber='C001'\"（指定客户）、"
            "\"FWRITTENOFFSTATUS='A'\"（未核销）、"
            "\"FOPENSTATUS='A'\"（未关闭）"
            "\n⚠️ 不同金蝶账套字段名可能不同（如 FCUSTOMERID vs FCustId），"
            "先调用 kingdee_get_fields('AR_Receivable') 确认可用字段。"
        ),
    )
    field_keys: str = Field(
        default=(
            "FID,FBillNo,FDATE,FDocumentStatus,"
            "FCUSTOMERID.FName,FCUSTOMERID.FNumber,"
            "FALLAMOUNTFOR,FNOTAXAMOUNTFOR,FRELATEHADPAYAMOUNT,"
            "FWRITTENOFFSTATUS,FOPENSTATUS,FENDDATE_H,"
            "FSETTLEORGID.FName,FISINIT"
        ),
        description=(
            "返回字段，逗号分隔。"
            "⚠️ 不同金蝶账套字段名可能不同（如 FCUSTOMERID vs FCustId），"
            "先调用 kingdee_get_fields('AR_Receivable') 确认可用字段。"
        ),
    )
    start_row: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class OutsourceOrderQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(
        default="FDocumentStatus='C' and FStatus not in ('6','7')",
        description=(
            "过滤条件，默认查已审核且未结案/结算的委外订单（即在制中）。"
            "示例："
            "\"FSupplierId.FName like '%华力%'\"（指定供应商）、"
            "\"FPlanFinishDate<='2026-08-31'\"（指定截止日前到期）、"
            "\"FStatus='1'\"（1=开工，3=完工，6=结案，7=结算）、"
            "\"FMaterialId.FSpecification='APT32F004B'\"（指定产品型号）、"
            "\"FLot.FNumber='AP5E047'\"（指定批次号）"
        ),
    )
    field_keys: str = Field(
        default=(
            "FID,FBillNo,FDate,FDocumentStatus,FStatus,"
            "FSupplierId.FName,FSupplierId.FNumber,"
            "FTreeEntity_FEntryID,"
            "FMaterialId.FNumber,FMaterialId.FName,FMaterialId.FSpecification,"
            "FQty,FStockInQty,FNoStockInQty,"
            "FPlanFinishDate,FUnitId.FName,"
            "FLot.FNumber,FPurOrderNo"
        ),
        description=(
            "返回字段，逗号分隔。"
            "注：F_XTR_Qty 为晶圆辅单位片数（自定义字段，如需可追加到 field_keys）"
        ),
    )
    start_row: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


# ─────────────────────────────────────────────
# Tools
# ─────────────────────────────────────────────

@mcp.tool(
    name="kingdee_query_bills",
    annotations={"title": "通用单据查询", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_bills(params: QueryInput) -> str:
    """查询金蝶云星空任意单据列表，支持过滤、排序和分页。

    适用 form_id 示例：PUR_PurchaseOrder（采购订单）、SAL_SaleOrder（销售订单）、
    STK_InStock（采购入库）、SAL_OUTSTOCK（销售出库）、STK_MisDelivery（其他出库）。

    也可查基础资料：BD_Currency（币别）、BD_AccountBook（账簿）、
    BD_VOUCHERGROUP（凭证字）、BD_RateType（汇率类型）等。这类表单的查询视图
    没有 FID 列，工具会自动去掉 FID 字段与 FID 排序，无需调用方特殊处理（#28）。

    Returns:
        str: JSON，含 form_id / count / has_more / data 字段；
             发生自动降级时额外带 notice 字段说明
    """
    try:
        result, notice = await _post_query(
            params.form_id, params.field_keys, params.filter_string,
            params.order_string, params.start_row, params.limit
        )
        rows = _rows(result)
        out = {
            "form_id": params.form_id, "start_row": params.start_row,
            "count": len(rows), "has_more": len(rows) == params.limit, "data": rows,
        }
        if notice:
            out["notice"] = notice
        return _fmt(out)
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_view_bill",
    annotations={"title": "查看单据详情", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_view_bill(params: ViewInput) -> str:
    """根据单据内码 FID 获取单据完整详情（含所有分录字段）。

    mode=summary（默认）：关联字段只保留 Id / Number / Name，大幅缩减体积，
        适合参照旧单建新单。完整数据动辄 10 万字符，summary 通常在 1 万以内。
    mode=full：返回原始 JSON。

    Returns:
        str: JSON 格式的单据数据
    """
    try:
        # View 使用 _post_raw（raw JSON body + 小写 formid，无 Model 包装）
        result = await _post_raw("view", params.form_id, {"Id": params.bill_id})
        if params.mode == "full":
            return _fmt(result)
        return _fmt(_simplify_view_result(result))
    except Exception as e:
        return _err(e)


def _simplify_view_result(data: Any) -> Any:
    """
    精简 view 返回：关联字段对象只保留 Id/Number/Name，去除 MultiLanguageText 等冗余。
    用于 view_bill summary 模式。
    """
    if isinstance(data, dict):
        # 关联基础资料对象的特征：含 Id 且含 Number 或 MultiLanguageText
        has_id = "Id" in data or "FID" in data
        has_number = "Number" in data
        has_mlt = "MultiLanguageText" in data
        if has_id and (has_number or has_mlt):
            slim: dict = {}
            if "Id" in data:
                slim["Id"] = data["Id"]
            if "FID" in data and "Id" not in slim:
                slim["Id"] = data["FID"]
            if "Number" in data:
                slim["Number"] = data["Number"]
            # 提取中文名
            if has_mlt:
                for item in data.get("MultiLanguageText", []):
                    if item.get("LocaleId") == 2052 and item.get("Name", "").strip():
                        slim["Name"] = item["Name"]
                        break
            return slim
        # 普通字典递归
        return {k: _simplify_view_result(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_simplify_view_result(item) for item in data]
    return data


@mcp.tool(
    name="kingdee_query_purchase_orders",
    annotations={"title": "查询采购订单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_purchase_orders(params: QueryInput) -> str:
    """查询采购订单（PUR_PurchaseOrder）列表。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定供应商: "FSupplierId.FNumber='S001'"
    - 指定日期: "FDate>='2024-01-01' and FDate<='2024-12-31'"
    - 未关闭: "FCloseStatus='A'"
    - 业务正常: "FBusinessClose='A'"

    推荐 field_keys（默认已包含关键执行字段）：
    FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FPurchaseDeptId.FName,
    FTaxAmount,FAllAmount,FReceiveQty,FStockInQty

    注：FTotalAmount/FLinkQty/FBusinessClose 等字段在 demo 环境可能不存在，
    如需关联数量，请用 FReceiveQty + FStockInQty 代替，或用 kingdee_get_fields 确认可用字段

    关联数量业务规则：
    - 关联数量 = 累计收料数量 + 累计入库数量
    - 关联数量 >= 订单数量时，采购订单无法下推收料单/入库单
    - 勾选控制交货数量时，关联数量 >= 交货下限时无法下推

    Returns:
        str: JSON 格式的采购订单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else (
                "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,"
                "FPurchaseDeptId.FName,FTaxAmount,FAllAmount,"
                "FReceiveQty,FStockInQty"
                # FLinkQty/FBusinessClose 在 demo 环境可能不存在，请用 kingdee_get_fields 确认
            )
        result = await _post("query", _query_payload(
            "PUR_PurchaseOrder", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_purchase_order_progress",
    annotations={"title": "查询采购订单执行进度", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_purchase_order_progress(params: PurchaseOrderProgressInput) -> str:
    """查询采购订单行明细及执行进度（含累计收料/入库数量）。

    与 kingdee_query_purchase_orders 的区别：
    - 本工具查询【表体分录级】字段，返回每行物料的详细执行情况
    - 默认返回已审核单据，可通过 filter_string 过滤

    返回的关键字段（demo 账套实测）：
    - FBillNo: 单据编号
    - FMaterialId.FNumber / FMaterialId.FName: 物料编码/名称
    - FQty: 订单数量
    - FReceiveQty: 累计收料数量
    - FStockInQty: 累计入库数量
    - FPrice: 单价（不含税）
    - FTaxPrice: 含税单价
    - FAllAmount: 价税合计

    以下字段需启用供应链模块后才存在（demo 环境可能不存在）：
    - FLinkQty: 关联数量（=累计收料数量+累计入库数量）
    - FBusinessClose: 业务关闭状态（A=正常，B=业务关闭）
    - FFreezeStatus: 冻结状态（A=正常，B=冻结）
    - FTerminateStatus: 终止状态（A=正常，B=终止）
    - FDlyCntl_Low / FDlyCntl_High: 交货下限/上限

    业务关闭规则（需启用供应链）：
    - 累计入库数量 >= 交货下限时，该行自动【业务关闭】
    - 累计入库数量 < 交货下限时，自动【业务反关闭】

    Returns:
        str: JSON 格式的采购订单执行进度列表
    """
    try:
        # 注：FLinkQty/FBusinessClose/FFreezeStatus/FTerminateStatus/FDlyCntl_* 在 demo 环境可能不存在
        # 如遇字段不存在错误，请用 kingdee_get_fields(form_id='PUR_PurchaseOrder') 确认
        field_keys = (
            "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,"
            "FMaterialId.FNumber,FMaterialId.FName,"
            "FQty,FReceiveQty,FStockInQty,"
            "FPrice,FTaxPrice,FAllAmount"
        )
        result = await _post("query", _query_payload(
            "PUR_PurchaseOrder", field_keys,
            params.filter_string or "FDocumentStatus='C'",
            "FBillNo DESC,FPOOrderEntry_LineID ASC",
            params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({
            "tip": (
                "FLinkQty=关联数量（=FReceiveQty+FStockInQty），"
                "FLinkQty>=FQty时无法下推；"
                "累计入库数量>=交货下限时该行自动业务关闭"
            ),
            "count": len(rows),
            "has_more": len(rows) == params.limit,
            "data": rows
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_sale_orders",
    annotations={"title": "查询销售订单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_sale_orders(params: QueryInput) -> str:
    """查询销售订单（SAL_SaleOrder）列表。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定客户: "FCustId.FNumber='C001'"

    推荐 field_keys：
    FID,FBillNo,FDate,FDocumentStatus,FCustId.FName,FSalesOrgId.FName,FTotalAmount

    Returns:
        str: JSON 格式的销售订单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FID,FBillNo,FDate,FDocumentStatus,FCustId.FName,FTotalAmount"
        result = await _post("query", _query_payload(
            "SAL_SaleOrder", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_sale_quotations",
    annotations={"title": "查询销售报价单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_sale_quotations(params: QueryInput) -> str:
    """查询销售报价单（SAL_Quotation）列表。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定客户: "FCUSTID.FNumber='C001'"
    - 未失效: "FExpiryDate>='2026-01-01'"

    推荐 field_keys（默认已包含关键字段）：
    FID,FBillNo,FDate,FDocumentStatus,FCUSTID.FName,FSalerId.FName,FExpiryDate

    注（本环境为二开定制，与标准字段不同）：
    - 销售员字段为 FSalerId（非标准 FSalesmanId），写 FSalesmanId 会 500
    - 主表无 FTotalAmount（金额在分录 FQUOTATIONFIN 内），如需金额请用
      kingdee_query_bills 指定分录字段，或用 kingdee_get_fields 确认可用字段

    Returns:
        str: JSON 格式的销售报价单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else (
                "FID,FBillNo,FDate,FDocumentStatus,"
                "FCUSTID.FName,FSalerId.FName,FExpiryDate"
            )
        result = await _post("query", _query_payload(
            "SAL_Quotation", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_stock_bills",
    annotations={"title": "查询出入库单据", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_stock_bills(params: QueryInput) -> str:
    """查询出入库相关单据。

    form_id 常用取值：
    - STK_InStock:        采购入库单
    - SAL_OUTSTOCK:       销售出库单
    - STK_MisDelivery:    其他出库单
    - STK_Miscellaneous:  其他入库单
    - STK_TransferDirect: 直接调拨单

    Returns:
        str: JSON 格式的出入库单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FID,FBillNo,FDate,FDocumentStatus,FStockOrgId.FName"
        result = await _post("query", _query_payload(
            params.form_id, fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"form_id": params.form_id, "count": len(rows), "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_inventory",
    annotations={"title": "查询即时库存", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_inventory(params: InventoryQueryInput) -> str:
    """查询即时库存数量（STK_Inventory）。

    常用 filter_string：
    - 指定物料: "FMaterialId.FNumber='MAT001'"
    - 指定仓库: "FStockId.FNumber='WH01'"
    - 有库存:   "FBaseQty>0"（默认已设置）

    Returns:
        str: JSON 格式的库存列表，含物料编码、名称、仓库、数量、单位
    """
    try:
        result = await _post("query", _query_payload(
            "STK_Inventory", params.field_keys, params.filter_string,
            "FMaterialId.FNumber ASC", params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_outsource_orders",
    annotations={"title": "查询委外加工订单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_outsource_orders(params: OutsourceOrderQueryInput) -> str:
    """查询委外加工订单（SUB_SubReqOrder）列表。

    委外加工订单记录外协生产任务，包含 CP 测试、封装、FT 成品测试等工序
    的委托加工情况，是 WIP 在制量、逾期分析、回货预测的核心数据来源。

    常用 filter_string：
    - 在制（未结案）：  "FDocumentStatus='C' and FStatus not in ('6','7')"（默认）
    - 指定供应商：     "FSupplierId.FName like '%华力%'"
    - 逾期未完工：     "FPlanFinishDate<GETDATE() and FStatus not in ('3','6','7')"
    - 30 天内到期：    "FPlanFinishDate>=GETDATE() and FPlanFinishDate<=DATEADD(day,30,GETDATE())"
    - 指定批次：       "FLot.FNumber='AP5E047'"
    - 指定产品型号：   "FMaterialId.FSpecification='APT32F004B'"
    - 已完工待入库：   "FStatus='3'"

    关键字段说明：
    - FQty：           委外订单总数量（颗）
    - FStockInQty：    已入库数量（已完工回厂的数量）
    - FNoStockInQty：  未入库在制量（FQty - FStockInQty，可为负表示超收）
    - FStatus：        执行状态（1=开工，3=完工，6=结案，7=结算）
    - FPlanFinishDate：计划完工日（逾期判断基准）
    - FPurOrderNo：    关联采购订单号（CP 委外专用，可反查晶圆来源采购单）
    - FLot.FNumber：   批次号（WIP 追溯用）
    - F_XTR_Qty：      晶圆辅单位片数（自定义扩展字段，如需可追加到 field_keys）

    💡 REMEMBER: 若报"字段不存在"，用 kingdee_get_fields('SUB_SubReqOrder') 确认该账套可用字段

    Returns:
        str: JSON，含 count / has_more / data 字段
    """
    try:
        result = await _post("query", _query_payload(
            "SUB_SubReqOrder", params.field_keys, params.filter_string,
            "FPlanFinishDate ASC,FBillNo ASC", params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({
            "count": len(rows),
            "has_more": len(rows) == params.limit,
            "data": rows,
        })
    except Exception as e:
        return _err(e, op="query_outsource_orders")


@mcp.tool(
    name="kingdee_query_receipts",
    annotations={"title": "查询收款单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_receipts(params: ReceiptQueryInput) -> str:
    """查询应收单（AR_Receivable）列表，支持按客户、日期、核销状态、打开状态过滤。

    应收单记录客户应收账款，包含应收金额、已核销金额、核销状态等信息，
    是营收、回款、应收余额、票据占比等财务指标的核心数据来源。

    常用 filter_string：
    - 已审核：        "FDocumentStatus='C'"（默认）
    - 指定客户：      "FCUSTOMERID.FNumber='C001'"
    - 指定月份：      "FDATE>='2026-01-01' and FDATE<='2026-01-31'"
    - 未核销：        "FWRITTENOFFSTATUS='A'"
    - 未关闭：        "FOPENSTATUS='A'"
    - 期初数据：      "FISINIT=true"（初始化单）或 "FISINIT=false"（业务单）

    关键字段说明：
    - FALLAMOUNTFOR：     应收总金额（原币含税），财务核心指标
    - FNOTAXAMOUNTFOR：   应收不含税金额（原币），用于综合毛利率计算
    - FRELATEHADPAYAMOUNT：已核销金额
    - FWRITTENOFFSTATUS： 核销状态（A=未核销，B=部分核销，C=完全核销）
    - FOPENSTATUS：       打开状态（A=未关闭，B=已关闭，C=部分关闭）
    - FENDDATE_H：        到期日
    - FISINIT：           是否为初始化单据（期初数据）

    ⚠️ 不同金蝶账套字段名可能不同（如 FCUSTOMERID 可能为 FCustId、FDate 可能为 FDATE），
    先调用 kingdee_get_fields('AR_Receivable') 确认该账套可用字段。

    Returns:
        str: JSON，含 count / has_more / data 字段
    """
    try:
        result = await _post("query", _query_payload(
            "AR_Receivable", params.field_keys, params.filter_string,
            "FDATE DESC,FBillNo DESC", params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({
            "count": len(rows),
            "has_more": len(rows) == params.limit,
            "data": rows,
        })
    except Exception as e:
        return _err(e, op="query_receipts")


@mcp.tool(
    name="kingdee_query_materials",
    annotations={"title": "查询物料档案", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_materials(params: MaterialQueryInput) -> str:
    """查询物料基础资料（BD_Material）。

    常用 filter_string：
    - 按编码前缀: "FNumber like 'HG%'"
    - 按名称模糊: "FName like '%钢板%'"
    - 已审核启用: "FDocumentStatus='C'"

    Returns:
        str: JSON 格式的物料列表，含编码、名称、规格、单位、物料分组
    """
    try:
        result = await _post("query", _query_payload(
            "BD_Material", params.field_keys, params.filter_string,
            "FNumber ASC", params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_partners",
    annotations={"title": "查询客户或供应商", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_partners(params: PartnerQueryInput) -> str:
    """查询客户（BD_Customer）或供应商（BD_Supplier）基础资料。

    partner_type 取值：BD_Customer 或 BD_Supplier

    Returns:
        str: JSON 格式的客户/供应商列表，含编码、名称、简称、联系人、电话
    """
    try:
        result = await _post("query", _query_payload(
            params.partner_type, params.field_keys, params.filter_string,
            "FNumber ASC", params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"type": params.partner_type, "count": len(rows), "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_save_bill",
    annotations={"title": "新建或修改单据", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_save_bill(params: SaveInput) -> str:
    """新建或修改金蝶单据（采购订单、销售订单等）。

    - 新建：model 中不传 FID
    - 修改：model 中必须传 FID，并设置 is_delete_entry=false 防止分录被删
    - 自动纠错：如字段名拼写错误（如 FSalesOrgId→FSaleOrgId），会自动修正

    新建采购订单 model 示例：
    {
      "FDate": "2024-01-15",
      "FSupplierId": {"FNumber": "S001"},
      "FPurchaseDeptId": {"FNumber": "D001"},
      "FPOOrderEntry": [
        {"FMaterialId": {"FNumber": "MAT001"}, "FQty": 100, "FPrice": 10.5, "FUnitID": {"FNumber": "PCS"}}
      ]
    }

    Returns:
        str: JSON，含新建单据的 FID 和单据编号 FBillNo
    """
    try:
        # 构建 Kingdee Save API 格式：
        # data 内部 Model（单据字段）和 NeedUpDateFields 等是同级兄弟节点
        model = dict(params.model)
        # 新建时 FID 设为 0，修改时保留原 FID
        model.setdefault("FID", 0)

        # 尝试自动修正字段名（基于元数据）
        auto_fixes = []
        unknown_fields = []
        validator = await _get_metadata_validator(params.form_id)
        if validator:
            model, auto_fixes, unknown_fields = validator.validate_and_fix(model)

        # ⚠️ 本环境金蝶 Save 对字段顺序敏感：财务信息(含 FIN，如 FQUOTATIONFIN)
        # 必须排在分录(含 ENTRY，如 FQUOTATIONENTRY)之前，否则分录单价被判定为 0
        # 而报“含税单价不能小于等于0”。做防御性排序：所有非 ENTRY 键（含 FIN/表头）
        # 统一置于 ENTRY 键之前，保持表头→FIN→ENTRY 的已知可用顺序。
        _keys = list(model.keys())
        _entry_keys = [k for k in _keys if "ENTRY" in k.upper()]
        _non_entry = [k for k in _keys if k not in _entry_keys]
        if _entry_keys and len(_non_entry) != len(_keys):
            model = {k: model[k] for k in _non_entry + _entry_keys}

        result = await _post_raw(
            "save",
            params.form_id,
            model,
            need_update_fields=params.need_update_fields,
            need_return_fields=["FID", "FBillNo"],
            is_delete_entry=params.is_delete_entry,
        )

        # 提取新建单据的 FID 和 FBillNo，使用结构化结果
        status_data = _result_status(result, "save")
        if status_data.get("success"):
            status_data["tip"] = "单据已保存为草稿，需要提交+审核后才能生效"
            # 如果有自动修正，记录到结果中（含中文字段名）
            if auto_fixes:
                status_data["auto_fixes"] = auto_fixes
                status_data["tip"] += f"（自动修正了 {len(auto_fixes)} 处字段名，详见 auto_fixes）"
            # 无法识别的字段必须报出来 —— 它们会被金蝶静默丢弃，用户以为传进去了
            if unknown_fields:
                status_data["unknown_fields"] = unknown_fields
                status_data["tip"] += (
                    f"（另有 {len(unknown_fields)} 个字段无法识别、金蝶可能不认，"
                    f"详见 unknown_fields）"
                )
        else:
            # 保存失败时也要报出字段问题 —— 这才是用户真正卡住的地方
            if auto_fixes:
                status_data["auto_fixes"] = auto_fixes
            if unknown_fields:
                status_data["unknown_fields"] = unknown_fields
                status_data["field_hint"] = (
                    "部分字段无法识别（见 unknown_fields），"
                    "请用 kingdee_get_fields 查该单据的真实字段名后重试"
                )
        return _fmt(status_data)
    except Exception as e:
        return _err(e, op="save")


# ─────────────────────────────────────────────
# 常用单据「已验证 model 骨架」模板
# 用途：AI 拿到骨架后只填业务数据，跳过"字段名/必填项摸索"的试错。
# 注意：骨架仅作起点，保存前务必用 kingdee_validate_bill 校验。
# 字段名以本环境（二开账套）实测为准。
# ─────────────────────────────────────────────
BILL_TEMPLATES: dict[str, dict] = {
    "SAL_Quotation": {
        "_desc": "销售报价单（标准销售报价单 XSBJD01_SYS）。客户字段为全大写 FCUSTID；销售组织 FSaleOrgId 必填；分录 FUnitID 必填。⚠️本环境 Save 对字段顺序敏感：财务信息 FQUOTATIONFIN 必须排在分录 FQUOTATIONENTRY 之前，否则含税单价被判定为 0 而保存失败；模板已将 FIN 置于 ENTRY 之前。",
        "FBillTypeID": {"FNumber": "XSBJD01_SYS"},
        "FSaleOrgId": {"FNumber": "100"},
        "FCUSTID": {"FNumber": "<客户编码, 如 CUST0001>"},
        "FQUOTATIONFIN": {"FSettleCurrId": {"FNumber": "PRE001"}},
        "FQUOTATIONENTRY": [
            {
                "FMaterialId": {"FNumber": "<物料编码>"},
                "FUnitID": {"FNumber": "<销售单位, 如 Pcs>"},
                "FQty": 1,
                "FPrice": 0.01,
                "FTaxPrice": 0.01,
                "FTaxRate": 13,
            }
        ],
    },
    "SAL_SaleOrder": {
        "_desc": "销售订单。FSaleOrgId 必填；客户 FCUSTID；分录 FSaleOrderEntry 含 FMaterialId/FUnitID/FQty/FPrice/FTaxPrice/FTaxRate。",
        "FBillTypeID": {"FNumber": "XSD01_SYS"},
        "FSaleOrgId": {"FNumber": "100"},
        "FCUSTID": {"FNumber": "<客户编码>"},
        "FSaleOrderEntry": [
            {
                "FMaterialId": {"FNumber": "<物料编码>"},
                "FUnitID": {"FNumber": "<销售单位>"},
                "FQty": 1,
                "FPrice": 0.01,
                "FTaxPrice": 0.01,
                "FTaxRate": 13,
            }
        ],
    },
    "PUR_PurchaseOrder": {
        "_desc": "采购订单。FPurchaseOrgId 必填；供应商 FSupplierId；业务类型 FBusinessType(FNumber=CG)；分录 key 必须是 FPOOrderEntry（非 PropertyName 的 POOrderEntry，也非 FPurchaseOrderEntry）含 FMaterialId/FUnitID/FPriceUnitId/FStockUnitID/FEntrySettleOrgId/FQty/FPrice/FTaxPrice/FTaxRate。",
        "FBillTypeID": {"FNumber": "CGDD01_SYS"},
        "FPurchaseOrgId": {"FNumber": "100"},
        "FBusinessType": {"FNumber": "CG"},
        "FSupplierId": {"FNumber": "<供应商编码>"},
        "FPOOrderEntry": [
            {
                "FMaterialId": {"FNumber": "<物料编码>"},
                "FUnitID": {"FNumber": "<采购单位>"},
                "FPriceUnitId": {"FNumber": "<计价单位>"},
                "FStockUnitID": {"FNumber": "<库存单位>"},
                "FEntrySettleOrgId": {"FNumber": "100"},
                "FQty": 1,
                "FPrice": 0.01,
                "FTaxPrice": 0.01,
                "FTaxRate": 13,
            }
        ],
    },
    "GL_VOUCHER": {
        "_desc": "总账凭证（记账凭证）。⚠️关键坑：(1)字段名用元数据 Key（带 F 前缀），金额=FDEBIT/FCREDIT、方向=FDC 字符串 '1'(借)/'-1'(贷)，勿用视图返回的 DEBIT/DC；(2)分录节点 key 必须是 FEntity；(3)辅助核算维度科目(如 2202 应付账款)必须在 FDetailID 给合法 FlexN 维度，否则该分录被静默丢弃→借贷不等；(4)现金/银行科目(1001/1002)还需录现金流量项目；(5)期间须为打开期间（已结账期间报'不允许录入已结账期间'）。下方为已验证可落库的骨架（借/贷均记 1601 固定资产，带 Flex10 资产类别维度），替换金额与科目即可；真实配对时维度科目请改用合法 FDetailID。",
        "FAccountBookID": {"FNumber": "001"},
        "FDate": "2020-02-28T00:00:00",
        "FVOUCHERGROUPID": {"FNumber": "PRE001"},
        "FVOUCHERGROUPNO": "18",
        "FDocumentStatus": "Z",
        "FBASECURRENCYID": {"FNumber": "PRE001"},
        "FACCBOOKORGID": {"FNumber": "100"},
        "FYEAR": 2020,
        "FPERIOD": 2,
        "FDEBITTOTAL": 100,
        "FCREDITTOTAL": 100,
        "FEntity": [
            {
                "FEXPLANATION": "借-固定资产",
                "FACCOUNTID": {"FNumber": "1601"},
                "FCURRENCYID": {"FNumber": "PRE001"},
                "FEXCHANGERATETYPE": {"FNumber": "HLTX01_SYS"},
                "FEXCHANGERATE": 1,
                "FDEBIT": 100,
                "FCREDIT": 0,
                "FDC": "1",
                "FAMOUNTFOR": 100,
                "FAmount": 100,
                "FDetailID": {"Flex10": {"Id": 3}}
            },
            {
                "FEXPLANATION": "贷-固定资产",
                "FACCOUNTID": {"FNumber": "1601"},
                "FCURRENCYID": {"FNumber": "PRE001"},
                "FEXCHANGERATETYPE": {"FNumber": "HLTX01_SYS"},
                "FEXCHANGERATE": 1,
                "FDEBIT": 0,
                "FCREDIT": 100,
                "FDC": "-1",
                "FAMOUNTFOR": 100,
                "FAmount": 100,
                "FDetailID": {"Flex10": {"Id": 3}}
            }
        ],
    },
}


@mcp.tool(
    name="kingdee_validate_bill",
    annotations={"title": "保存前校验单据", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_validate_bill(params: SaveInput) -> str:
    """保存前校验单据模型（不真正保存），秒级反馈结构是否正确，避免反复试错。

    返回：
    - ok: 是否通过（无缺失必填、无结构问题）
    - is_new: 是否新建（model 无 FID）
    - auto_fixes: 将被自动更名的字段 [{"from","to","location"}]（如 FCustId→FCUSTID）
    - missing_required: 缺失的顶层必填字段
    - entry_issues: 分录中缺失的必填子字段 / 结构异常
    - suggestions: 修正建议清单

    典型用法：先用本工具校验 -> 按 suggestions 修正 -> 再调用 kingdee_save_bill，一次成功。
    """
    try:
        model = dict(params.model)
        model.setdefault("FID", 0)

        validator = await _get_metadata_validator(params.form_id)
        if not validator:
            return _fmt({"ok": False, "error": "无法获取该表单元数据，无法校验（请检查 form_id 是否正确或网络是否可达）"})

        fixed, fixes, unknown = validator.validate_and_fix(model)

        # 缺失必填（顶层，非分录）
        head_field_names = {k for k, d in validator.fields.items() if not d.is_entry}
        present_top = set(fixed.keys())
        missing_required = [req for req in validator.get_required_fields() if req not in present_top]

        # 分录必填检查
        entry_issues = []
        for entry_name, entry_def in validator.fields.items():
            if not entry_def.is_entry or entry_name not in fixed:
                continue
            req_children = {c.name for c in entry_def.children if c.must_input}
            entries = fixed[entry_name]
            if not isinstance(entries, list):
                entry_issues.append({"entry": entry_name, "issue": "应为数组"})
                continue
            for idx, ent in enumerate(entries):
                if not isinstance(ent, dict):
                    continue
                miss = [c for c in req_children if c not in ent]
                if miss:
                    entry_issues.append({"entry": entry_name, "row": idx, "missing_required": miss})

        # —— 服务端真实校验（核心修复）——
        # 上面的静态检查只比对元数据必填项，无法感知辅助核算维度(FDetailID)、借贷平衡等
        # 运行期约束，导致「静态 ok 但 save 报 借贷不等/分录不合法」的信任危机。
        # 这里改调 K3 的 Validate 操作，把运行期错误在保存前暴露出来。
        # 若服务端校验不可用（网络/权限），降级为静态结果并标注 ran=false，不阻塞校验本身。
        server_errors: list = []
        server_validate_ok: Optional[bool] = True
        try:
            real = await _post_raw("validate", params.form_id, fixed)
            server_errors = _parse_kingdee_errors(real)
            rs = real.get("Result", real) if isinstance(real, dict) else {}
            st = rs.get("ResponseStatus", {})
            server_validate_ok = isinstance(st, dict) and st.get("IsSuccess", True)
        except Exception:
            server_validate_ok = None  # 服务端校验未执行（如网络/权限问题）

        # —— GL 凭证专用本地业务校验 ——
        # 实测确认：K3 的 DynamicFormService.Validate 对 GL 凭证的「借贷不平 / 分录维度缺失」
        # 是放行的（返回 IsSuccess:true），只有 Save 才报。为兑现「validate 拦截 save 会炸的事」，
        # 这里在保存前做本地业务校验（无需再打一次网络）：
        #   1) 每条分录必须携带合法 FDetailID（自由科目也需空组合），否则 K3 保存时丢弃该分录；
        #   2) 所有分录 FDEBIT 合计 == FCREDIT 合计。
        gl_local_errors: list = []
        if params.form_id == "GL_VOUCHER":
            entries = fixed.get("FEntity")
            if isinstance(entries, list):
                t_debit = t_credit = 0.0
                for idx, ent in enumerate(entries):
                    if not isinstance(ent, dict):
                        continue
                    if not ent.get("FDetailID"):
                        gl_local_errors.append({
                            "message": f"第{idx+1}行分录缺少 FDetailID，K3 保存时会丢弃该分录（导致借贷不平/分录不合法）",
                            "reason": "GL 每个分录都必须携带合法 FDetailID；自由科目也需空组合，否则 K3 丢弃该分录",
                            "suggestion": "补充 FDetailID：维度科目给对应 FlexN:Id；自由科目给空组合（如 {\"Flex10\":{\"Id\":0}} 或参考 kingdee_get_bill_template GL_VOUCHER）",
                        })
                    try:
                        t_debit += float(ent.get("FDEBIT") or 0)
                        t_credit += float(ent.get("FCREDIT") or 0)
                    except (TypeError, ValueError):
                        pass
                if abs(t_debit - t_credit) > 1e-6:
                    gl_local_errors.append({
                        "message": f"借贷不平衡：借方合计 {t_debit} ≠ 贷方合计 {t_credit}",
                        "reason": "分录借方合计与贷方合计不相等（或被丢弃的分录导致有效借贷合计为 0）",
                        "suggestion": "确认每条分录 FDEBIT/FCREDIT 已正确填写且借贷合计相等",
                    })

        ok = (len(missing_required) == 0 and len(entry_issues) == 0 and len(unknown) == 0
              and server_validate_ok is not False and not gl_local_errors)
        display_errors = list(server_errors) + gl_local_errors
        suggestions = []
        if missing_required:
            suggestions.append(f"补齐顶层必填字段：{', '.join(missing_required)}")
        for ei in entry_issues:
            if "missing_required" in ei:
                suggestions.append(f"{ei['entry']} 第{ei['row']}行缺失必填：{', '.join(ei['missing_required'])}")
        if fixes:
            suggestions.append(
                f"保存时将自动修正 {len(fixes)} 处字段名（详见 auto_fixes，含中文字段名对照）"
            )
        for u in unknown:
            suggestions.append(
                f"字段「{u['field']}」无法识别，将被忽略 —— "
                f"请用 kingdee_get_fields 查真实字段名（详见 unknown_fields）"
            )
        for se in display_errors:
            extra = f" —— {se.get('suggestion')}" if se.get("suggestion") else ""
            suggestions.append(f"[校验] {se.get('message')}{extra}")

        return _fmt({
            "ok": ok,
            "is_new": model.get("FID", 0) in (0, None, ""),
            "auto_fixes": fixes,
            "unknown_fields": unknown,
            "missing_required": missing_required,
            "entry_issues": entry_issues,
            "server_validate": {
                "ran": server_validate_ok is not None,
                "ok": server_validate_ok if server_validate_ok is not None else "unknown",
                "errors": server_errors,
            },
            "gl_checks": gl_local_errors,
            "suggestions": suggestions,
            "tip": "校验通过（含服务端校验 + GL 业务校验），可直接调用 kingdee_save_bill" if ok else "请按 suggestions 修正后再保存",
        })
    except Exception as e:
        return _err(e, op="validate")


@mcp.tool(
    name="kingdee_get_bill_template",
    annotations={"title": "获取单据模板", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_get_bill_template(form_id: str) -> str:
    """获取常用单据的「已验证 model 骨架」模板（销售报价单/销售订单/采购订单等）。

    返回该表单的正确字段名、必填项、分录必填字段组成的 model 示例，AI 只需替换占位符填业务数据，
    跳过字段摸索。占位符形如 <客户编码>。保存前建议再用 kingdee_validate_bill 校验。

    支持的 form_id：SAL_Quotation / SAL_SaleOrder / PUR_PurchaseOrder / GL_VOUCHER（其它表单返回提示）。
    """
    try:
        tpl = BILL_TEMPLATES.get(form_id)
        if not tpl:
            return _fmt({
                "ok": False,
                "form_id": form_id,
                "supported": list(BILL_TEMPLATES.keys()),
                "tip": "该表单暂无预置模板，请用 kingdee_get_fields 查真实字段后自行构造 model，并用 kingdee_validate_bill 校验",
            })
        return _fmt({
            "ok": True,
            "form_id": form_id,
            "desc": tpl.get("_desc", ""),
            "template": {k: v for k, v in tpl.items() if k != "_desc"},
            "tip": "替换 <...> 占位符后调用 kingdee_validate_bill 校验，再 kingdee_save_bill 保存",
        })
    except Exception as e:
        return _err(e, op="get_bill_template")


@mcp.tool(
    name="kingdee_create_voucher",
    annotations={"title": "创建总账凭证（确定性）", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_create_voucher(params: CreateVoucherInput) -> str:
    """确定性创建总账凭证（GL_VOUCHER）——调用方无需知道任何金蝶内部字段名。

    这是「业务型 MCP」与「API 包装器」的分水岭：调用方只描述业务，MCP 内部自动完成
    字段映射(FDEBIT/FCREDIT/FDC) → 维度映射(FDetailID 最小 flex 对象) → 借贷平衡校验
    → 会计期间推导 → 服务端 Validate → Save → 反查验证 的全链路，把这次测试踩过的坑
    （查询字段≠Save字段、FDetailID 组合Id导致反序列化失败、借贷不等）全部内置消化。

    与 kingdee_save_bill 的关系：save_bill 要求调用方自己拼金蝶 Save 字段（易踩坑）；
    本工具在 save_bill 之上提供一层「业务确定性」封装，适合同一业务反复、可重复、可验证地创建。

    入参（友好语义，见 CreateVoucherInput）：
    - entries：分录列表，每条 {account, explanation?, debit?, credit?, currency?, dimensions?}
        * account：科目 FNumber，如 "1601" / "2202.01"
        * debit/credit：借贷二选一
        * dimensions：核算维度（业务语义，Agent 无需知道 Flex/FDetailID）
            - {"supplier":"供应商A"} 维度类型 + 业务名/编码，MCP 自动查科目→维度方案→Flex位→FID
            - {"supplier":123}      维度类型 + 已知 FID
            - {"Flex4":123}         已是 Flex 位 + FID（跳过动态解析）
          自由科目（无维度要求）传 {} 或不传即可
    - doc_date：业务日期 YYYY-MM-DD[...]，用于推导会计期间（须为打开期间）
    - book/org/voucher_group/voucher_group_no：账簿/组织/凭证字/凭证号段，默认 001/100/PRE001/18
    - year/period：可覆盖推导出的会计年/期
    - status：单据状态，默认 "Z"（创建/未审核，可删改）

    返回：JSON，含 bill_id / bill_no / 反查结果 / tip。失败返回结构化错误（含 K3 原始 message）。
    """
    try:
        from kingdee_mcp.builders.voucher import VoucherEntry, create_voucher

        entries = [
            VoucherEntry(
                account=e.account,
                explanation=e.explanation or "",
                debit=float(e.debit or 0.0),
                credit=float(e.credit or 0.0),
                currency=e.currency or "PRE001",
                exchange_rate_type=e.exchange_rate_type or "HLTX01_SYS",
                exchange_rate=float(e.exchange_rate or 1.0),
                dimensions=dict(e.dimensions or {}),
            )
            for e in params.entries
        ]

        view = await create_voucher(
            entries=entries,
            book=params.book,
            org=params.org,
            voucher_group=params.voucher_group,
            voucher_group_no=params.voucher_group_no,
            doc_date=params.doc_date,
            year=params.year,
            period=params.period,
            status=params.status,
            currency=params.currency,
            verify=True,
        )

        rs = view.get("Result", view) if isinstance(view, dict) else {}
        inner = rs.get("Result", rs) if isinstance(rs, dict) else rs
        bill_id = (inner.get("Id") or inner.get("FID")
                   or rs.get("Id") or rs.get("FID"))
        bill_no = (inner.get("BillNo") or inner.get("FBillNo")
                   or rs.get("BillNo") or rs.get("FBillNo"))
        return _fmt({
            "ok": True,
            "bill_id": bill_id,
            "bill_no": bill_no,
            "verify": view,
            "tip": "凭证已创建为草稿(Z)，可提交+审核后生效。dimensions 用业务语义即可"
                   "（如 {'supplier':'供应商A'}），MCP 会自动查科目维度方案并定位 Flex 位与 FID；"
                   "若账套元数据不可用会降级到速查表并告警。",
        })
    except Exception as e:
        return _err(e, op="create_voucher")


@mcp.tool(
    name="kingdee_refresh_metadata",
    annotations={"title": "刷新表单元数据缓存", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_refresh_metadata(form_id: str) -> str:
    """强制重新从金蝶拉取指定表单的元数据（忽略内存/磁盘缓存），用于表单结构变更后刷新。

    返回是否成功及字段数量。刷新后 kingdee_validate_bill / kingdee_save_bill 将使用最新字段定义。
    """
    try:
        metadata = await _query_metadata(form_id, force=True)
        if not metadata:
            return _fmt({"ok": False, "form_id": form_id, "error": "元数据拉取失败（检查 form_id / 网络 / 登录态）"})
        validator = MetadataValidator(metadata, form_id=form_id)
        MetadataValidator.set(form_id, validator)
        return _fmt({
            "ok": True,
            "form_id": form_id,
            "field_count": len(validator.fields),
            "tip": "元数据已刷新，校验/保存将使用新定义",
        })
    except Exception as e:
        return _err(e, op="refresh_metadata")


@mcp.tool(
    name="kingdee_submit_bills",
    annotations={"title": "提交单据", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_submit_bills(params: BillIdsInput) -> str:
    """提交单据（草稿 → 待审核）。

    返回结构化结果：success=true 时包含 next_action 字段，建议调用 kingdee_audit_bills 完成审核。

    Returns:
        str: JSON，含 success / next_action / bill_ids 字段
    """
    try:
        succeeded, failed = [], []
        for bill_id in params.bill_ids:
            try:
                r = await _post_raw("submit", params.form_id, {"Ids": bill_id})
                s = _result_status(r, "submit")
                if s.get("success"):
                    succeeded.append(bill_id)
                else:
                    failed.append({"id": bill_id, "errors": s.get("errors", [])})
            except Exception as ex:
                failed.append({"id": bill_id, "error": f"{type(ex).__name__}: {ex}"[:300]})
        return _fmt({
            "op": "submit", "success": len(failed) == 0,
            "total": len(params.bill_ids),
            "succeeded_count": len(succeeded), "failed_count": len(failed),
            "succeeded_ids": succeeded, "failed_details": failed,
            "next_action": "audit" if len(succeeded) > 0 else None,
            "next_action_desc": "建议调用 kingdee_audit_bills 审核已提交单据" if succeeded else None,
        })
    except Exception as e:
        return _err(e, op="submit")


@mcp.tool(
    name="kingdee_audit_bills",
    annotations={"title": "审核单据", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_audit_bills(params: BillIdsInput) -> str:
    """审核单据（待审核 → 已审核）。

    返回结构化结果：success=true 时表示单据已生效，next_action=null。

    Returns:
        str: JSON，含 success / bill_ids 字段
    """
    try:
        succeeded, failed = [], []
        for bill_id in params.bill_ids:
            try:
                r = await _post_raw("audit", params.form_id, {"Ids": bill_id})
                s = _result_status(r, "audit")
                if s.get("success"):
                    succeeded.append(bill_id)
                else:
                    failed.append({"id": bill_id, "errors": s.get("errors", [])})
            except Exception as ex:
                failed.append({"id": bill_id, "error": f"{type(ex).__name__}: {ex}"[:300]})
        return _fmt({
            "op": "audit", "success": len(failed) == 0,
            "total": len(params.bill_ids),
            "succeeded_count": len(succeeded), "failed_count": len(failed),
            "succeeded_ids": succeeded, "failed_details": failed,
            "tip": "单据已审核生效。如需修改，请先调用 kingdee_unaudit_bills 反审核" if succeeded else None,
        })
    except Exception as e:
        return _err(e, op="audit")


@mcp.tool(
    name="kingdee_unaudit_bills",
    annotations={"title": "反审核单据", "readOnlyHint": False, "destructiveHint": True,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_unaudit_bills(params: BillIdsInput) -> str:
    """反审核单据（已审核 → 待审核）。反审核后可重新修改和提交。

    返回结构化结果：success=true 时表示单据已回到待审核状态。

    Returns:
        str: JSON，含 success / bill_ids 字段
    """
    try:
        succeeded, failed = [], []
        for bill_id in params.bill_ids:
            try:
                r = await _post_raw("unaudit", params.form_id, {"Ids": bill_id})
                s = _result_status(r, "unaudit")
                if s.get("success"):
                    succeeded.append(bill_id)
                else:
                    failed.append({"id": bill_id, "errors": s.get("errors", [])})
            except Exception as ex:
                failed.append({"id": bill_id, "error": f"{type(ex).__name__}: {ex}"[:300]})
        return _fmt({
            "op": "unaudit", "success": len(failed) == 0,
            "total": len(params.bill_ids),
            "succeeded_count": len(succeeded), "failed_count": len(failed),
            "succeeded_ids": succeeded, "failed_details": failed,
            "tip": "已反审核，可修改后重新提交+审核" if succeeded else None,
        })
    except Exception as e:
        return _err(e, op="unaudit")


@mcp.tool(
    name="kingdee_delete_bills",
    annotations={"title": "删除单据", "readOnlyHint": False, "destructiveHint": True,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_delete_bills(params: BillIdsInput) -> str:
    """删除单据（仅草稿状态可删除，已提交/已审核的单据需先反审核）。

    返回结构化结果：success=true 时表示删除成功。

    Returns:
        str: JSON，含 success / bill_ids 字段
    """
    try:
        succeeded, failed = [], []
        for bill_id in params.bill_ids:
            try:
                r = await _post_raw("delete", params.form_id, {"Ids": bill_id})
                s = _result_status(r, "delete")
                if s.get("success"):
                    succeeded.append(bill_id)
                else:
                    failed.append({"id": bill_id, "errors": s.get("errors", [])})
            except Exception as ex:
                failed.append({"id": bill_id, "error": f"{type(ex).__name__}: {ex}"[:300]})
        return _fmt({
            "op": "delete", "success": len(failed) == 0,
            "total": len(params.bill_ids),
            "succeeded_count": len(succeeded), "failed_count": len(failed),
            "succeeded_ids": succeeded, "failed_details": failed,
            "tip": "已删除成功的单据不可恢复，请重新创建" if succeeded else None,
        })
    except Exception as e:
        return _err(e, op="delete")


# ─────────────────────────────────────────────
# 标准动作执行工具（ExecuteOperation / CancelAssign）
# 撤销 / 作废 / 整单关闭 / 反关闭 / 禁用 / 反禁用
# action 依据：范探源 2026-08-07 三重证据查证（元数据 OperationNumber +
# OperationNumberConst.cs 反编译 + 官方论坛/第三方实测）。
# 端点：Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.ExecuteOperation.common.kdsvc
#   （⚠️ 服务端真正认 ExecuteOperation，QA 严过关 2026-08-07 真机实测；
#     旧拼写 ExcuteOperation 虽 HTTP200 但实际空引用）。
# 请求体：opNumber 在顶层（与 formid 平级），data 为业务参数 JSON 字符串（不含 Operation）；
#   撤销（kingdee_cancel_bills）走独立端点 CancelAssign（无需 opNumber）。
# ─────────────────────────────────────────────

class ExecuteActionInput(BaseModel):
    """ExecuteOperation / CancelAssign 标准动作输入（撤销/作废/整单关闭/反关闭/禁用/反禁用等）。

    bill_ids 与 bill_nos 至少提供一个；都传时优先用 bill_ids（Ids 逗号拼接）。
    """
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(
        ..., description="单据/基础资料 FormId，如 SAL_SaleOrder、PUR_Requisition、BD_Customer"
    )
    bill_ids: Optional[List[str]] = Field(
        default=None, description="单据内码 FID 列表（优先），如 ['100123'] 或 ['100123','100124']"
    )
    bill_nos: Optional[List[str]] = Field(
        default=None, description="单据编号 FBillNo 列表，如 ['CGDD000025']（bill_ids 未提供时使用）"
    )
    operation: Optional[str] = Field(
        default=None,
        description="显式操作编码 Operation，如 YLBillClose、BillClose、Forbid。"
                    "整单关闭/反关闭动作随表单而异，二开单据或元数据解析失败时请显式传入。",
    )

    @model_validator(mode="after")
    def _check_at_least_one_target(self) -> "ExecuteActionInput":
        if not self.bill_ids and not self.bill_nos:
            raise ValueError(
                "bill_ids 与 bill_nos 至少提供一个：请传单据内码 FID 列表（bill_ids）"
                "或单据编号列表（bill_nos）"
            )
        if self.bill_ids is not None and len(self.bill_ids) == 0:
            raise ValueError("bill_ids 不能为空列表")
        if self.bill_nos is not None and len(self.bill_nos) == 0:
            raise ValueError("bill_nos 不能为空列表")
        return self


async def _resolve_execute_operation(form_id: str, operation_hint: Optional[str],
                                     match_names: List[str],
                                     exclude_names: Optional[List[str]] = None):
    """解析 ExecuteOperation 的 opNumber 操作编码。

    优先级：显式 operation 参数 > 该 form_id 元数据 Operations 中文名匹配。

    Returns:
        (op_number, source, matched_name, available_ops):
          - op_number: 解析出的操作编码（如 YLBillClose / BillClose / Forbid）；None 表示无法确定
          - source: "explicit"（用户显式传 operation）| "metadata"（元数据中文名匹配）| None
          - matched_name: 命中的操作中文名（source="metadata" 时有值）
          - available_ops: 该表单全部操作 [{number, name}]（用于错误提示）
    """
    if operation_hint:
        return operation_hint, "explicit", "", []

    available: List[dict] = []
    metadata = await _query_metadata(form_id)
    if metadata:
        try:
            ops = metadata.get("Result", {}).get("NeedReturnData", {}).get("Operations") or []
        except Exception:
            ops = []
        for op in ops:
            num = op.get("OperationNumber") or ""
            if not num:
                continue
            zh = ""
            for n in op.get("OperationName") or []:
                if isinstance(n, dict) and n.get("Key") == 2052 and n.get("Value"):
                    zh = n["Value"]
                    break
            if not zh:
                for n in op.get("OperationName") or []:
                    if isinstance(n, dict) and n.get("Value"):
                        zh = n["Value"]
                        break
            available.append({"number": num, "name": zh})

    excludes = set(exclude_names or [])
    # 1) 精确中文名匹配（无歧义，最优先）
    for kw in match_names:
        for a in available:
            if a["name"] == kw:
                return a["number"], "metadata", a["name"], available
    # 2) 包含匹配（排除 反/业务/行/应付/终止/冻结 等干扰词，避免误匹配 反关闭/业务关闭/行关闭）
    for a in available:
        name = a["name"]
        if not name:
            continue
        if any(x in name for x in excludes):
            continue
        if any(kw in name for kw in match_names):
            return a["number"], "metadata", name, available
    return None, None, "", available


def _operation_resolve_error(form_id: str, action_desc: str, available: List[dict]) -> str:
    """构造“无法自动解析操作编码”的明确中文错误，提示显式传 operation。"""
    if available:
        named = [f"{a['name']}({a['number']})" for a in available if a["name"]]
        ops_desc = "、".join(named) if named else "、".join(a["number"] for a in available)
        avail_tip = f"该表单元数据可用的操作：{ops_desc}"
    else:
        avail_tip = "未能读取该表单元数据（可先调用 kingdee_refresh_metadata 刷新缓存后重试）"
    return (
        f"无法自动确定 {form_id} 的『{action_desc}』操作编码（Operation）。"
        f"该动作编码随表单而异（如整单关闭：SAL_SaleOrder=YLBillClose、"
        f"PUR_Requisition=BillClose），无法静态推断。请在调用时显式传 operation 参数"
        f"（二开单据尤其需要），或先在表单元数据 Operations 中确认编码。{avail_tip}"
    )


async def _run_execute_action(params: ExecuteActionInput, action: str,
                              op_label: str, source: str = "fixed",
                              matched_name: str = "",
                              endpoint: str = "execute") -> str:
    """ExecuteOperation / CancelAssign 标准动作的共用实现。

    - endpoint="execute"（默认）：走 ExecuteOperation，action 作为**顶层 opNumber** 传入
      （QA 严过关 2026-08-07 真机实测格式：opNumber 与 formid 平级，data 只放业务参数）；
    - endpoint="cancel_assign"：走独立 CancelAssign 端点（撤销），无需 opNumber。
    构造业务参数 data（Ids 逗号拼接或 Numbers 列表）→ _post_raw → 结构化返回。
    """
    try:
        business: dict[str, Any] = {}
        if params.bill_ids:
            business["Ids"] = ",".join(params.bill_ids)
        else:
            business["Numbers"] = params.bill_nos

        if endpoint == "cancel_assign":
            result = await _post_raw("cancel_assign", params.form_id, business)
        else:
            result = await _post_raw("execute", params.form_id, business, op_number=action)

        status_data = _result_status(result, op_label)
        status_data["form_id"] = params.form_id
        status_data["action"] = action
        status_data["action_source"] = source
        status_data["endpoint"] = endpoint
        if matched_name:
            status_data["matched_operation_name"] = matched_name
        # 💡 REMEMBER: _result_status 返回的是 fid/ids（不是 id），此处保持口径一致
        if status_data.get("success"):
            status_data["tip"] = (
                f"已在 {params.form_id} 上执行操作『{action}』（端点 {endpoint}）。"
                "注意：返回标识为 fid/ids（非 id），读取时请用 fid 或 ids 字段。"
            )
        return _fmt(status_data)
    except Exception as e:
        return _err(e, op=op_label)


@mcp.tool(
    name="kingdee_cancel_bills",
    annotations={"title": "撤销单据/基础资料", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_cancel_bills(params: ExecuteActionInput) -> str:
    """撤销单据或基础资料（草稿/审批中状态回退，action=CancelAssign）。

    - FormId 参数化通用工具（非某单专用，理由：撤销是标准动作应走通用工具防重复），
      适用于单据 + 基础资料（如 SAL_SaleOrder / PUR_Requisition / BD_Customer / BD_Material 等）。
    - action 依据：范探源 2026-08-07 三重证据查证（元数据 OperationNumber +
      OperationNumberConst.cs 反编译 + 官方论坛/第三方实测），撤销 = CancelAssign
      （旧文档误作 Cancel，勿引用）。
    - 端点：默认走**独立 CancelAssign 端点**（无需 opNumber，QA 严过关 2026-08-07 真机验证
      B→D 成功），data={"Ids":"1,2,3"} 或 {"Numbers":[...]}，比走 ExecuteOperation 更简单直接。
    - 传参：bill_ids（FID 列表，优先）或 bill_nos（单据编号列表），至少一个。
    - 二开单据自定义撤销动作时，可显式传 operation 覆盖默认 CancelAssign（此时走
      ExecuteOperation + 顶层 opNumber）。

    Returns:
        str: JSON，含 success / fid / ids / action / endpoint 字段（注意是 fid/ids 而非 id）
    """
    if params.operation:
        # 二开自定义撤销动作 → 走 ExecuteOperation + 顶层 opNumber
        return await _run_execute_action(params, params.operation, "cancel_assign", "explicit")
    # 标准撤销 → 走独立 CancelAssign 端点（无需 opNumber，真机验证 B→D 成功）
    return await _run_execute_action(params, "CancelAssign", "cancel_assign", "fixed",
                                     endpoint="cancel_assign")


@mcp.tool(
    name="kingdee_void_bills",
    annotations={"title": "作废单据", "readOnlyHint": False, "destructiveHint": True,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_void_bills(params: ExecuteActionInput) -> str:
    """作废单据（opNumber=Cancel，非 Invalid！全库无 Invalid 常量）。

    - FormId 参数化通用工具（非某单专用，理由：作废是标准动作应走通用工具防重复），
      仅适用于单据（如 SAL_SaleOrder / PUR_PurchaseOrder / STK_InStock 等）。
    - action 依据：范探源 2026-08-07 三重证据查证——作废 = Cancel，
      旧文档误作 Invalid（OperationNumberConst.cs 反编译确认全库无 Invalid 常量），勿引用。
    - 端点/格式：ExecuteOperation，opNumber=Cancel 放**顶层**（与 formid 平级），
      data 只放业务参数 {"Ids":"..."} 或 {"Numbers":[...]}（QA 严过关真机实测格式）。
    - 传参：bill_ids（FID 列表，优先）或 bill_nos（单据编号列表），至少一个。
    - 二开单据自定义作废动作时，可显式传 operation 覆盖默认 Cancel。

    Returns:
        str: JSON，含 success / fid / ids / action / endpoint 字段（注意是 fid/ids 而非 id）
    """
    action = params.operation or "Cancel"
    source = "explicit" if params.operation else "fixed"
    return await _run_execute_action(params, action, "void", source)


@mcp.tool(
    name="kingdee_close_bill",
    annotations={"title": "整单关闭单据", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_close_bill(params: ExecuteActionInput) -> str:
    """整单关闭单据（已审核单据业务关闭，opNumber 随表单而异）。

    - FormId 参数化通用工具（非某单专用，理由：整单关闭是标准动作应走通用工具防重复），
      适用于单据（销售订单、采购申请单、发货通知单等）。
    - action 依据：范探源 2026-08-07 三重证据查证 + QA 严过关真机实测——整单关闭
      opNumber 因表单而异（如 SAL_SaleOrder=YLBillClose、PUR_Requisition=BillClose、
      PUR_PurchaseOrder=BillClose、SAL_DELIVERYNOTICE=BillClose），无法静态固定，需真机确认。
    - 端点/格式：ExecuteOperation，opNumber 放顶层，data 只放业务参数。
    - 解析优先级：显式 operation 参数 > 该 form_id 元数据 Operations 按中文名
      「整单关闭/关闭单据」匹配 OperationNumber（复用元数据缓存 _query_metadata）；
      匹配不到返回明确中文错误（提示显式传 operation）。
    - 传参：bill_ids（FID 列表，优先）或 bill_nos（单据编号列表），至少一个。

    Returns:
        str: JSON，含 success / fid / ids / action / action_source / endpoint 字段
    """
    if params.operation:
        action, source, matched = params.operation, "explicit", ""
    else:
        action, source, matched, available = await _resolve_execute_operation(
            params.form_id, None,
            match_names=["整单关闭", "关闭单据"],
            exclude_names=["反", "业务", "行", "应付", "终止", "冻结"],
        )
        if not action:
            return _fmt({
                "error": True, "op": "close", "success": False,
                "form_id": params.form_id,
                "message": _operation_resolve_error(params.form_id, "整单关闭", available),
            })
    return await _run_execute_action(params, action, "close", source, matched)


@mcp.tool(
    name="kingdee_unclose_bill",
    annotations={"title": "整单反关闭单据", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_unclose_bill(params: ExecuteActionInput) -> str:
    """整单反关闭单据（已整单关闭的单据恢复业务，opNumber 随表单而异）。

    - FormId 参数化通用工具（非某单专用，理由：反关闭是标准动作应走通用工具防重复），
      适用于单据（销售订单、采购申请单、发货通知单等）。
    - action 依据：范探源 2026-08-07 三重证据查证 + QA 严过关真机实测——反关闭
      opNumber 因表单而异（如 SAL_SaleOrder=YLUnBillClose、PUR_Requisition=Unclose、
      PUR_PurchaseOrder=BillUnClose、SAL_DELIVERYNOTICE=UncloseBill），无法静态固定，需真机确认。
    - 端点/格式：ExecuteOperation，opNumber 放顶层，data 只放业务参数。
    - 解析优先级：显式 operation 参数 > 该 form_id 元数据 Operations 按中文名
      「整单反关闭/反关闭」匹配 OperationNumber（复用元数据缓存 _query_metadata）；
      匹配不到返回明确中文错误（提示显式传 operation）。
    - 传参：bill_ids（FID 列表，优先）或 bill_nos（单据编号列表），至少一个。

    Returns:
        str: JSON，含 success / fid / ids / action / action_source / endpoint 字段
    """
    if params.operation:
        action, source, matched = params.operation, "explicit", ""
    else:
        action, source, matched, available = await _resolve_execute_operation(
            params.form_id, None,
            match_names=["整单反关闭", "反关闭"],
            exclude_names=["业务", "行", "应付"],
        )
        if not action:
            return _fmt({
                "error": True, "op": "unclose", "success": False,
                "form_id": params.form_id,
                "message": _operation_resolve_error(params.form_id, "整单反关闭", available),
            })
    return await _run_execute_action(params, action, "unclose", source, matched)


@mcp.tool(
    name="kingdee_forbid_bills",
    annotations={"title": "禁用基础资料", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_forbid_bills(params: ExecuteActionInput) -> str:
    """禁用基础资料（opNumber=Forbid，非 UnForbid；Disable 已废弃慎用）。

    - FormId 参数化通用工具（非某单专用，理由：禁用是标准动作应走通用工具防重复），
      仅适用于基础资料（如 BD_Customer / BD_Supplier / BD_Material / BD_Stock 等）。
    - action 依据：范探源 2026-08-07 三重证据查证 + QA 严过关真机实测——禁用 = Forbid，
      Disable 已废弃慎用，勿用 UnForbid（无此常量）。
    - 端点/格式：ExecuteOperation，opNumber=Forbid 放**顶层**，data 只放业务参数。
    - 传参：bill_ids（FID 列表，优先）或 bill_nos（编号列表，基础资料用 FNumber），至少一个。
    - 二开基础资料自定义禁用动作时，可显式传 operation 覆盖默认 Forbid。

    Returns:
        str: JSON，含 success / fid / ids / action / endpoint 字段（注意是 fid/ids 而非 id）
    """
    action = params.operation or "Forbid"
    source = "explicit" if params.operation else "fixed"
    return await _run_execute_action(params, action, "forbid", source)


@mcp.tool(
    name="kingdee_enable_bills",
    annotations={"title": "反禁用基础资料", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_enable_bills(params: ExecuteActionInput) -> str:
    """反禁用基础资料（opNumber=Enable）。

    - FormId 参数化通用工具（非某单专用，理由：反禁用是标准动作应走通用工具防重复），
      仅适用于基础资料（如 BD_Customer / BD_Supplier / BD_Material / BD_Stock 等）。
    - action 依据：范探源 2026-08-07 三重证据查证 + QA 严过关真机实测——反禁用 = Enable。
    - 端点/格式：ExecuteOperation，opNumber=Enable 放**顶层**，data 只放业务参数。
    - 传参：bill_ids（FID 列表，优先）或 bill_nos（编号列表，基础资料用 FNumber），至少一个。
    - 二开基础资料自定义反禁用动作时，可显式传 operation 覆盖默认 Enable。

    Returns:
        str: JSON，含 success / fid / ids / action / endpoint 字段（注意是 fid/ids 而非 id）
    """
    action = params.operation or "Enable"
    source = "explicit" if params.operation else "fixed"
    return await _run_execute_action(params, action, "enable", source)


class PushDownInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(..., description="源单据类型，如 SAL_SaleOrder、PUR_PurchaseOrder")
    target_form_id: str = Field(..., description="目标单据类型，如 SAL_OUTSTOCK、STK_InStock")
    source_bill_nos: List[str] = Field(
        ..., description="源单据编号列表（FBillNo），如 CGDD000025", min_length=1
    )
    rule_id: str = Field(
        default="",
        description="转换规则 ID（RuleId），如 PUR_PurchaseOrder-PUR_ReceiveBill。"
                    "未指定时由系统默认规则决定（下推失败时请尝试显式指定）"
    )
    enable_default_rule: bool = Field(
        default=False,
        description="是否启用默认转换规则。设为 true 时，Kingdee 自动使用该单据的默认下推规则，"
                    "无需手动指定 rule_id（生产环境常用）"
    )
    draft_on_fail: bool = Field(
        default=False,
        description="保存失败时是否暂存（非必填：暂存的单据没有单据编号）。"
                    "设为 true当下推后保存报错时，目标单据会转为暂存状态而非直接失败"
    )


@mcp.tool(
    name="kingdee_push_bill",
    annotations={"title": "下推单据", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_push_bill(params: PushDownInput) -> str:
    """将源单据下推生成目标单据（如销售订单下推销售出库单、采购订单下推采购入库单）。

    常用下推场景：
    - 销售订单 → 销售出库单:  form_id=SAL_SaleOrder,    target_form_id=SAL_OUTSTOCK
    - 采购订单 → 采购入库单:  form_id=PUR_PurchaseOrder, target_form_id=STK_InStock
    - 采购订单 → 收料通知单:  form_id=PUR_PurchaseOrder, target_form_id=PUR_ReceiveBill
    - 销售订单 → 销售退货单:  form_id=SAL_SaleOrder,    target_form_id=SAL_RETURNSTOCK

    转换规则说明：
    - 默认（rule_id=空，enable_default_rule=false）：Kingdee 使用系统配置的默认转换规则
    - enable_default_rule=true：强制启用该单据的默认下推规则，忽略 rule_id
    - rule_id 显式指定：绕过默认规则，直接使用指定规则（下推失败时常用此方式）

    采购订单下推限制（关联数量规则）：
    - 采购订单【关联数量】>=【订单数量】时，无法下推收料单/入库单
      （关联数量 = 累计收料数量 + 累计入库数量）
    - 勾选【控制交货数量】时：
      - 关联数量 >= 交货下限时，无法下推
      - 关联数量 + 本次下推数量 > 交货上限时，目标单据无法保存
    - 单据状态必须为"已审核"，且未关闭、业务状态为"正常"

    响应包含：
    - Result.ResponseStatus：保存结果（IsSuccess 判断整体是否成功）
    - Result.ConvertResponseStatus：每行下推转换结果（可查看具体分录成功/失败）

    Returns:
        str: JSON，含 success / bill_nos / next_action 字段（成功时包含目标单据编号）
    """
    try:
        push_data: dict[str, Any] = {
            "TargetFormId": params.target_form_id,
            "Numbers": params.source_bill_nos,
        }
        if params.rule_id:
            push_data["RuleId"] = params.rule_id
        if params.enable_default_rule:
            push_data["IsEnableDefaultRule"] = "true"
        if params.draft_on_fail:
            push_data["IsDraftWhenSaveFail"] = "true"
        result = await _post_raw("push", params.form_id, push_data)
        status_data = _result_status(result, "push")
        # 提取生成的目标单据编号
        rs = result.get("Result", result) if isinstance(result, dict) else {}
        numbers = rs.get("Numbers", [])
        ids = rs.get("Ids", [])
        if status_data.get("success"):
            status_data["source_bill_nos"] = params.source_bill_nos
            status_data["target_form_id"] = params.target_form_id
            if numbers:
                status_data["target_bill_nos"] = numbers
            if ids:
                status_data["target_fids"] = ids if isinstance(ids, list) else [ids]
            status_data["tip"] = (
                f"已生成 {len(numbers)} 张目标单据，"
                "请依次调用 kingdee_submit_bills + kingdee_audit_bills 完成提交和审核"
            )
        return _fmt(status_data)
    except Exception as e:
        return _err(e, op="push")


# ─────────────────────────────────────────────
# 复合工作流工具（高层）：避免 AI 漏掉中间步骤导致的目标漂移
# ─────────────────────────────────────────────

class CreateAndAuditInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(..., description="单据类型，如 SAL_SaleOrder、PUR_PurchaseOrder")
    model: dict = Field(..., description="单据字段（同 kingdee_save_bill 的 model）")
    need_update_fields: List[str] = Field(default_factory=list, description="修改时需更新的字段名")
    is_delete_entry: bool = Field(default=True, description="保存时是否清空原分录")


class PushAndAuditInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(..., description="源单据类型，如 PUR_PurchaseOrder")
    target_form_id: str = Field(..., description="目标单据类型，如 STK_InStock")
    source_bill_nos: List[str] = Field(..., min_length=1, description="源单 FBillNo 列表")
    rule_id: str = Field(default="", description="转换规则 ID，demo 环境通常必填")
    enable_default_rule: bool = Field(default=False, description="启用默认下推规则（生产环境常用）")
    draft_on_fail: bool = Field(default=False, description="保存失败时目标单暂存（暂存的单无单据编号）")
    auto_submit_audit: bool = Field(
        default=True,
        description="为 false 时只下推不审核，目标单留为草稿。需要在 push 后做人工校验时关闭。",
    )


def _step_failed_status(result: Any, op: str) -> dict:
    """run a _post_raw 已返回 result 后，检查是否业务失败，构造步骤记录。"""
    return _result_status(result, op)


@mcp.tool(
    name="kingdee_create_and_audit",
    annotations={"title": "创建并审核单据（一站式）", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_create_and_audit(params: CreateAndAuditInput) -> str:
    """一次性走完 Save → Submit → Audit 三步，避免 AI 漏掉中间步骤。

    任意一步失败即停止（不自动重试），返回 halted_at 和 recovery_hint 告诉 AI
    从哪里手动接手。失败日志按整体 op="create_and_audit" 记录一次（不会三倍膨胀）。

    适用场景：明确要"一条龙"创建并使单据生效，没有中间审批/校验需求。
    需要中间步骤校验时，请改用手工链路 kingdee_save_bill → kingdee_submit_bills → kingdee_audit_bills。

    Returns:
        str: JSON。成功：success=true、halted_at=null、steps 三条均 success。
             失败：success=false、halted_at 指出卡点、recovery_hint 给出下一步建议。
    """
    steps: list[dict] = []
    out: dict[str, Any] = {"op": "create_and_audit", "success": False, "halted_at": None, "steps": steps}

    # Step 1: Save
    try:
        model = dict(params.model)
        model.setdefault("FID", 0)
        save_result = await _post_raw(
            "save",
            params.form_id,
            model,
            need_update_fields=params.need_update_fields,
            need_return_fields=["FID", "FBillNo"],
            is_delete_entry=params.is_delete_entry,
        )
    except Exception as e:
        steps.append({"op": "save", "success": False, "exception": f"{type(e).__name__}: {e}"})
        out["halted_at"] = "save"
        out["recovery_hint"] = "Save 抛异常未生成草稿，无需清理。修正 model 后重试 kingdee_create_and_audit 或调用 kingdee_save_bill。"
        return _err(e, extra_errors=[{"step": "save", "stage_summary": out}], op="create_and_audit")

    save_status = _result_status(save_result, "save")
    fid = save_status.get("fid")
    bill_no = save_status.get("bill_no")
    step_save = {"op": "save", "success": save_status.get("success", False)}
    if fid:
        step_save["fid"] = fid
        out["fid"] = fid
    if bill_no:
        step_save["bill_no"] = bill_no
        out["bill_no"] = bill_no
    if not save_status.get("success"):
        step_save["errors"] = save_status.get("errors", [])
        steps.append(step_save)
        out["halted_at"] = "save"
        out["errors"] = save_status.get("errors", [])
        out["recovery_hint"] = "Save 失败：检查 errors[].matched.suggestion；修正 model 后重试。"
        # 失败日志只在 composite 层记一次
        try:
            from scripts.failure_log import FailureLogger
            FailureLogger().log("create_and_audit", out)
        except Exception:
            pass
        return _fmt(out)
    steps.append(step_save)

    # Step 2: Submit
    try:
        submit_result = await _post_raw("submit", params.form_id, {"Ids": str(fid)})
    except Exception as e:
        steps.append({"op": "submit", "success": False, "exception": f"{type(e).__name__}: {e}"})
        out["halted_at"] = "submit"
        out["recovery_hint"] = (
            f"草稿已生成 (fid={fid}, bill_no={bill_no})。Submit 抛异常。"
            f"可手动调用 kingdee_submit_bills(form_id=\"{params.form_id}\", bill_ids=[\"{fid}\"]) 重试，"
            f"或先 kingdee_delete_bills 清理草稿。"
        )
        return _err(e, extra_errors=[{"step": "submit", "stage_summary": out}], op="create_and_audit")

    submit_status = _result_status(submit_result, "submit")
    step_submit = {"op": "submit", "success": submit_status.get("success", False)}
    if not submit_status.get("success"):
        step_submit["errors"] = submit_status.get("errors", [])
        steps.append(step_submit)
        out["halted_at"] = "submit"
        out["errors"] = submit_status.get("errors", [])
        out["recovery_hint"] = (
            f"草稿已生成 (fid={fid})。Submit 失败：检查 errors[].matched.suggestion。"
            f"修正后调用 kingdee_submit_bills(form_id=\"{params.form_id}\", bill_ids=[\"{fid}\"]) 重试。"
        )
        try:
            from scripts.failure_log import FailureLogger
            FailureLogger().log("create_and_audit", out)
        except Exception:
            pass
        return _fmt(out)
    steps.append(step_submit)

    # Step 3: Audit
    try:
        audit_result = await _post_raw("audit", params.form_id, {"Ids": str(fid)})
    except Exception as e:
        steps.append({"op": "audit", "success": False, "exception": f"{type(e).__name__}: {e}"})
        out["halted_at"] = "audit"
        out["recovery_hint"] = (
            f"已 Save+Submit (fid={fid})。Audit 抛异常。"
            f"可手动调用 kingdee_audit_bills(form_id=\"{params.form_id}\", bill_ids=[\"{fid}\"]) 重试。"
        )
        return _err(e, extra_errors=[{"step": "audit", "stage_summary": out}], op="create_and_audit")

    audit_status = _result_status(audit_result, "audit")
    step_audit = {"op": "audit", "success": audit_status.get("success", False)}
    if not audit_status.get("success"):
        step_audit["errors"] = audit_status.get("errors", [])
        steps.append(step_audit)
        out["halted_at"] = "audit"
        out["errors"] = audit_status.get("errors", [])
        out["recovery_hint"] = (
            f"已 Save+Submit (fid={fid})。Audit 失败（典型原因：必录字段未补、关联数据缺失）："
            f"检查 errors[].matched.suggestion；修正后调用 kingdee_audit_bills 重试。"
        )
        try:
            from scripts.failure_log import FailureLogger
            FailureLogger().log("create_and_audit", out)
        except Exception:
            pass
        return _fmt(out)
    steps.append(step_audit)

    out["success"] = True
    out["next_action"] = None
    out["tip"] = "工作流完成，单据已审核生效。如需修改，请先 kingdee_unaudit_bills 反审核。"
    return _fmt(out)


@mcp.tool(
    name="kingdee_push_and_audit",
    annotations={"title": "下推并审核目标单（一站式）", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_push_and_audit(params: PushAndAuditInput) -> str:
    """一次性走完 Push → (可选 Submit + Audit) 全流程。

    Push 生成的目标单默认是草稿；本工具自动批量提交+审核所有生成的目标单 FID。
    任何一步失败即停止；失败日志按整体 op="push_and_audit" 记录一次。

    auto_submit_audit=False 时退化为纯 push（与 kingdee_push_bill 等价，但返回 steps 结构）。

    Returns:
        str: JSON。含 steps、target_bill_nos、target_fids、halted_at / recovery_hint。
    """
    steps: list[dict] = []
    out: dict[str, Any] = {
        "op": "push_and_audit", "success": False, "halted_at": None, "steps": steps,
        "source_bill_nos": params.source_bill_nos, "target_form_id": params.target_form_id,
    }

    # Step 1: Push
    push_data: dict[str, Any] = {
        "TargetFormId": params.target_form_id,
        "Numbers": params.source_bill_nos,
    }
    if params.rule_id:
        push_data["RuleId"] = params.rule_id
    if params.enable_default_rule:
        push_data["IsEnableDefaultRule"] = "true"
    if params.draft_on_fail:
        push_data["IsDraftWhenSaveFail"] = "true"

    try:
        push_result = await _post_raw("push", params.form_id, push_data)
    except Exception as e:
        steps.append({"op": "push", "success": False, "exception": f"{type(e).__name__}: {e}"})
        out["halted_at"] = "push"
        out["recovery_hint"] = "Push 抛异常，未生成目标单。检查源单状态/转换规则/连通性后重试。"
        return _err(e, extra_errors=[{"step": "push", "stage_summary": out}], op="push_and_audit")

    push_status = _result_status(push_result, "push")
    rs = push_result.get("Result", push_result) if isinstance(push_result, dict) else {}
    target_bill_nos = rs.get("Numbers", []) or []
    target_fids_raw = rs.get("Ids", []) or []
    target_fids = [str(x) for x in (target_fids_raw if isinstance(target_fids_raw, list) else [target_fids_raw])]

    step_push: dict[str, Any] = {"op": "push", "success": push_status.get("success", False)}
    if target_bill_nos:
        step_push["target_bill_nos"] = target_bill_nos
        out["target_bill_nos"] = target_bill_nos
    if target_fids:
        step_push["target_fids"] = target_fids
        out["target_fids"] = target_fids
    if not push_status.get("success"):
        step_push["errors"] = push_status.get("errors", [])
        steps.append(step_push)
        out["halted_at"] = "push"
        out["errors"] = push_status.get("errors", [])
        out["recovery_hint"] = (
            "Push 失败：检查 errors[].matched.suggestion；常见原因——关联数量已达上限、"
            "转换规则不匹配、源单未审核。"
        )
        try:
            from scripts.failure_log import FailureLogger
            FailureLogger().log("push_and_audit", out)
        except Exception:
            pass
        return _fmt(out)
    steps.append(step_push)

    # 不需要后续 submit+audit
    if not params.auto_submit_audit:
        out["success"] = True
        out["tip"] = (
            f"已生成 {len(target_bill_nos)} 张目标草稿单。auto_submit_audit=False，"
            "请按需手动 kingdee_submit_bills + kingdee_audit_bills。"
        )
        out["next_action"] = "submit+audit"
        return _fmt(out)

    if not target_fids:
        out["halted_at"] = "submit"
        out["recovery_hint"] = "Push 成功但未返回目标 FID，无法自动 Submit。请用 target_bill_nos 反查 FID。"
        out["errors"] = [{"message": "Push response missing Ids"}]
        return _fmt(out)

    # Step 2: Submit（逐条，因金蝶 API 每次只接受单个 Ids）
    submit_succeeded, submit_failed = [], []
    for fid in target_fids:
        try:
            r = await _post_raw("submit", params.target_form_id, {"Ids": fid})
            s = _result_status(r, "submit")
            if s.get("success"):
                submit_succeeded.append(fid)
            else:
                submit_failed.append({"id": fid, "errors": s.get("errors", [])})
        except Exception as ex:
            submit_failed.append({"id": fid, "error": f"{type(ex).__name__}: {ex}"[:300]})
    step_submit = {"op": "submit", "success": len(submit_failed) == 0,
                   "succeeded": submit_succeeded, "failed": submit_failed}
    if not step_submit["success"]:
        steps.append(step_submit)
        out["halted_at"] = "submit"
        out["errors"] = submit_failed
        out["recovery_hint"] = (
            f"目标草稿已生成 fids={target_fids}。Submit 部分或全部失败：检查 failed[].errors。"
        )
        try:
            from scripts.failure_log import FailureLogger
            FailureLogger().log("push_and_audit", out)
        except Exception:
            pass
        return _fmt(out)
    steps.append(step_submit)

    # Step 3: Audit（逐条）
    audit_ids = submit_succeeded
    audit_succeeded, audit_failed = [], []
    for fid in audit_ids:
        try:
            r = await _post_raw("audit", params.target_form_id, {"Ids": fid})
            s = _result_status(r, "audit")
            if s.get("success"):
                audit_succeeded.append(fid)
            else:
                audit_failed.append({"id": fid, "errors": s.get("errors", [])})
        except Exception as ex:
            audit_failed.append({"id": fid, "error": f"{type(ex).__name__}: {ex}"[:300]})
    step_audit = {"op": "audit", "success": len(audit_failed) == 0,
                  "succeeded": audit_succeeded, "failed": audit_failed}
    if not step_audit["success"]:
        steps.append(step_audit)
        out["halted_at"] = "audit"
        out["errors"] = audit_failed
        out["recovery_hint"] = (
            f"已 Push+Submit 目标单 fids={target_fids}。Audit 部分或全部失败：检查 failed[].errors；"
            f"修正后调用 kingdee_audit_bills 重试。"
        )
        try:
            from scripts.failure_log import FailureLogger
            FailureLogger().log("push_and_audit", out)
        except Exception:
            pass
        return _fmt(out)
    steps.append(step_audit)

    out["success"] = True
    out["next_action"] = None
    out["tip"] = (
        f"工作流完成：已下推并审核 {len(target_fids)} 张目标单 ({params.target_form_id})。"
    )
    return _fmt(out)


# ─────────────────────────────────────────────
# 二开收/付款单一站式工具
# 解决金蝶 WebAPI push 不携带字段的问题（push+save 补值+submit+audit 一次完成）
# ─────────────────────────────────────────────

class CreateLxBillingInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    kind: Literal["receipt", "payment"] = Field(
        ..., description="receipt=二开收款单(基于销售订单)；payment=二开付款单(基于采购订单)"
    )
    source_bill_no: str = Field(
        ..., description="源单 FBillNo：receipt 填销售订单号(SAL_SaleOrder)，payment 填采购订单号(PUR_PurchaseOrder)"
    )
    amount: float = Field(..., gt=0, description="收/付款金额，写入 F_TRNV_Amount_bh8")
    business_date: str = Field(default="", description="业务日期 YYYY-MM-DD，空则用 push 时的默认值")

    # receipt 专用
    receive_type: str = Field(
        default="1", description="[receipt] 收款类型 F_TRNV_ReceiveType: 1=预收 / 2=尾款"
    )
    po_no: str = Field(default="", description="[receipt] 客户 PO 号 F_TRNV_PONo")

    # payment 专用
    push_down_type: int = Field(
        default=2, ge=1, le=3,
        description="[payment] 下推类型 F_TRNV_PushDownType: 1=按付款计划 / 2,3=按订单分录"
    )
    so_no: str = Field(
        default="",
        description="[payment] 关联销售订单号 F_TRNV_SONo（毛利闭环必填，否则无法对账）"
    )
    water_bill_number: str = Field(
        default="", description="[payment] 银行流水号 F_TRNV_WaterBillNumber"
    )

    # 通用明细字段
    material_number: str = Field(
        default="",
        description="物料编码（FNumber），写入 F_TRNV_Material(receipt) / F_TRNV_MaterialId(payment)"
    )
    qty: float = Field(
        default=0,
        description="数量：receipt 写入 F_TRNV_Qty2，payment 写入 F_TRNV_Qty"
    )
    original_price: float = Field(default=0, description="原价 F_TRNV_OriginalPrice")
    unit_price: float = Field(default=0, description="单价 F_TRNV_UnitPrice")

    # 工作流控制
    auto_audit: bool = Field(
        default=True,
        description="True 一站式做完 submit+audit；False 仅留草稿（导入后人工核对场景）"
    )
    rule_id: str = Field(default="", description="转换规则 ID，空则用默认")
    enable_default_rule: bool = Field(
        default=True, description="启用默认转换规则（生产环境推荐 True）"
    )


@mcp.tool(
    name="kingdee_create_lx_billing",
    annotations={"title": "创建二开收/付款单（一站式）", "readOnlyHint": False,
                 "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_create_lx_billing(params: CreateLxBillingInput) -> str:
    """二开收款单(TRNV_Receipt)/付款单(TRNV_PaymentSlip) 一站式创建：push → save 补字段 → submit → audit。

    背景：金蝶 WebAPI push 接口对二开收/付款单 **不会携带业务字段**（金额、物料、SONo 等全为空/0），
    必须在 push 后用 save 把字段补上才能进入审核。本工具把这四步合并，专为账套初始化导在途收/付款数据设计。

    工作流：
    1. push: 源单(SAL_SaleOrder/PUR_PurchaseOrder) → 草稿目标单（保留 _LK 上下游关联）
    2. save: 把 amount / material / qty / so_no 等业务字段写入草稿（is_delete_entry=false 不破坏 _LK）
    3. submit + audit（auto_audit=True 时）

    任一步失败立即停止，返回 halted_at 和 recovery_hint 指引手工接手。

    Returns:
        str: JSON。含 steps、target_bill_no、target_fid、halted_at / recovery_hint。
    """
    is_receipt = params.kind == "receipt"
    target_form_id = "TRNV_Receipt" if is_receipt else "TRNV_PaymentSlip"
    source_form_id = "SAL_SaleOrder" if is_receipt else "PUR_PurchaseOrder"
    op_name = "create_lx_receipt" if is_receipt else "create_lx_payment"

    steps: list[dict] = []
    out: dict[str, Any] = {
        "op": op_name, "success": False, "halted_at": None, "steps": steps,
        "kind": params.kind, "source_bill_no": params.source_bill_no,
        "target_form_id": target_form_id,
    }

    # ── Step 1: Push 生成草稿 ──────────────────────────
    push_data: dict[str, Any] = {
        "TargetFormId": target_form_id,
        "Numbers": [params.source_bill_no],
    }
    if params.rule_id:
        push_data["RuleId"] = params.rule_id
    if params.enable_default_rule:
        push_data["IsEnableDefaultRule"] = "true"

    try:
        push_result = await _post_raw("push", source_form_id, push_data)
    except Exception as e:
        steps.append({"op": "push", "success": False, "exception": f"{type(e).__name__}: {e}"})
        out["halted_at"] = "push"
        out["recovery_hint"] = "Push 抛异常，未生成目标单。检查源单状态/连通性后重试。"
        return _err(e, extra_errors=[{"step": "push", "stage_summary": out}], op=op_name)

    push_status = _result_status(push_result, "push")
    rs = push_result.get("Result", push_result) if isinstance(push_result, dict) else {}
    response_status = rs.get("ResponseStatus", {}) if isinstance(rs, dict) else {}
    success_entities = response_status.get("SuccessEntitys", []) or []
    target_fids = [str(x) for x in (rs.get("Ids", []) or [])]
    if not target_fids and success_entities:
        target_fids = [
            str(e.get("Id"))
            for e in success_entities
            if isinstance(e, dict) and e.get("Id") not in (None, "", 0)
        ]
    target_bill_nos = rs.get("Numbers", []) or []
    if not target_bill_nos and success_entities:
        target_bill_nos = [
            e.get("Number")
            for e in success_entities
            if isinstance(e, dict) and e.get("Number")
        ]

    step_push: dict[str, Any] = {"op": "push", "success": push_status.get("success", False)}
    if target_bill_nos:
        step_push["target_bill_nos"] = target_bill_nos
        out["target_bill_no"] = target_bill_nos[0]
    if target_fids:
        step_push["target_fids"] = target_fids
        out["target_fid"] = target_fids[0]

    if not push_status.get("success") or not target_fids:
        step_push["errors"] = push_status.get("errors", [])
        steps.append(step_push)
        out["halted_at"] = "push"
        out["errors"] = push_status.get("errors", [])
        out["recovery_hint"] = (
            "Push 失败：检查源单是否已审核且未关闭；二开单据要求源单为已审核状态。"
        )
        return _fmt(out)
    steps.append(step_push)

    target_fid = target_fids[0]

    # 从 SuccessEntitys 取明细 EntryIds（避免 save 时金蝶把 _LK 关联当作新行重建）
    entry_ids: list = []
    if success_entities and isinstance(success_entities[0], dict):
        eids_obj = success_entities[0].get("EntryIds", {})
        if isinstance(eids_obj, dict):
            entry_ids = eids_obj.get("FEntity", []) or []

    # ── Step 2: Save 补业务字段 ──────────────────────────
    entry_row: dict[str, Any] = {"F_TRNV_Amount_bh8": params.amount}
    if entry_ids:
        # 关键：保持原分录 EntryID，避免覆盖丢失 _LK 关联
        entry_row["FEntryID"] = entry_ids[0]

    if is_receipt:
        if params.receive_type:
            entry_row["F_TRNV_ReceiveType"] = params.receive_type
        if params.po_no:
            entry_row["F_TRNV_PONo"] = params.po_no
        if params.material_number:
            entry_row["F_TRNV_Material"] = {"FNumber": params.material_number}
        if params.qty:
            entry_row["F_TRNV_Qty2"] = params.qty
    else:
        entry_row["F_TRNV_PushDownType"] = params.push_down_type
        if params.so_no:
            entry_row["F_TRNV_SONo"] = params.so_no
        if params.water_bill_number:
            entry_row["F_TRNV_WaterBillNumber"] = params.water_bill_number
        if params.material_number:
            entry_row["F_TRNV_MaterialId"] = {"FNumber": params.material_number}
        if params.qty:
            entry_row["F_TRNV_Qty"] = params.qty

    if params.original_price:
        entry_row["F_TRNV_OriginalPrice"] = params.original_price
    if params.unit_price:
        entry_row["F_TRNV_UnitPrice"] = params.unit_price

    save_model: dict[str, Any] = {
        "FID": int(target_fid),
        "FEntity": [entry_row],
    }
    if params.business_date:
        save_model["F_TRNV_BusinessDate"] = params.business_date

    try:
        save_result = await _post_raw(
            "save", target_form_id, save_model,
            need_return_fields=["FID", "FBillNo"],
            is_delete_entry=False,  # 关键：保留 push 时建立的 _LK 关联
        )
    except Exception as e:
        steps.append({"op": "save", "success": False, "exception": f"{type(e).__name__}: {e}"})
        out["halted_at"] = "save"
        out["recovery_hint"] = (
            f"Push 已生成草稿 fid={target_fid}, billno={out.get('target_bill_no')}。"
            f"Save 抛异常，手动 view_bill 后用 save_bill 补字段。"
        )
        return _err(e, extra_errors=[{"step": "save", "stage_summary": out}], op=op_name)

    save_status = _result_status(save_result, "save")
    step_save = {"op": "save", "success": save_status.get("success", False)}
    if not save_status.get("success"):
        step_save["errors"] = save_status.get("errors", [])
        steps.append(step_save)
        out["halted_at"] = "save"
        out["errors"] = save_status.get("errors", [])
        out["recovery_hint"] = (
            f"Push 成功但 Save 字段补值失败 fid={target_fid}。"
            f"检查 errors[].suggestion；常见：物料编码不存在、金额格式错误。"
        )
        return _fmt(out)
    steps.append(step_save)

    if not params.auto_audit:
        out["success"] = True
        out["next_action"] = "submit+audit"
        out["tip"] = (
            f"已生成 {target_form_id} 草稿 fid={target_fid} ({out.get('target_bill_no')})，"
            f"业务字段已补值。auto_audit=False，请手动调用 kingdee_submit_bills + kingdee_audit_bills。"
        )
        return _fmt(out)

    # ── Step 3: Submit ──────────────────────────
    try:
        submit_result = await _post_raw("submit", target_form_id, {"Ids": [target_fid]})
    except Exception as e:
        steps.append({"op": "submit", "success": False, "exception": f"{type(e).__name__}: {e}"})
        out["halted_at"] = "submit"
        out["recovery_hint"] = (
            f"Push+Save 已成功 fid={target_fid}。Submit 异常，"
            f"手动 kingdee_submit_bills(form_id=\"{target_form_id}\", bill_ids=[\"{target_fid}\"]) 重试。"
        )
        return _err(e, extra_errors=[{"step": "submit", "stage_summary": out}], op=op_name)

    submit_status = _result_status(submit_result, "submit")
    step_submit = {"op": "submit", "success": submit_status.get("success", False)}
    if not submit_status.get("success"):
        step_submit["errors"] = submit_status.get("errors", [])
        steps.append(step_submit)
        out["halted_at"] = "submit"
        out["errors"] = submit_status.get("errors", [])
        out["recovery_hint"] = (
            f"Submit 失败 fid={target_fid}。检查 errors[].suggestion；"
            f"常见：必填字段缺失、币别未配汇率。"
        )
        return _fmt(out)
    steps.append(step_submit)

    # ── Step 4: Audit ──────────────────────────
    try:
        audit_result = await _post_raw("audit", target_form_id, {"Ids": [target_fid]})
    except Exception as e:
        steps.append({"op": "audit", "success": False, "exception": f"{type(e).__name__}: {e}"})
        out["halted_at"] = "audit"
        out["recovery_hint"] = (
            f"Submit 已成功 fid={target_fid}。Audit 异常，"
            f"手动 kingdee_audit_bills(form_id=\"{target_form_id}\", bill_ids=[\"{target_fid}\"]) 重试。"
        )
        return _err(e, extra_errors=[{"step": "audit", "stage_summary": out}], op=op_name)

    audit_status = _result_status(audit_result, "audit")
    step_audit = {"op": "audit", "success": audit_status.get("success", False)}
    if not audit_status.get("success"):
        step_audit["errors"] = audit_status.get("errors", [])
        steps.append(step_audit)
        out["halted_at"] = "audit"
        out["errors"] = audit_status.get("errors", [])
        out["recovery_hint"] = (
            f"Audit 失败 fid={target_fid}。常见：金额=0 / 工作流权限不足。"
        )
        return _fmt(out)
    steps.append(step_audit)

    out["success"] = True
    out["next_action"] = None
    closing = (
        f"工作流完成：{target_form_id} {out.get('target_bill_no')} 已审核生效，金额={params.amount}"
    )
    if not is_receipt and params.so_no:
        closing += f"（关联销售订单 F_TRNV_SONo={params.so_no}，毛利闭环已建立）"
    out["tip"] = closing
    return _fmt(out)


# ─────────────────────────────────────────────
# 系统设置工具：用户/角色/权限/编码规则/系统配置查询
# ─────────────────────────────────────────────

class UserQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(default="", description="过滤条件，如 \"FUserID.FNumber='admin'\"")
    field_keys: str = Field(default="FUserID,FName,FNumber,FDepartment.FName,FIsActive", description="返回字段")
    start_row: int = Field(default=0, ge=0, description="分页起始行")
    limit: int = Field(default=20, ge=1, le=100, description="每页条数")


class RoleQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(default="", description="过滤条件")
    field_keys: str = Field(default="FRoleID,FName,FNumber,FIsActive", description="返回字段")
    start_row: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class PermissionQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(default="", description="过滤条件，如 \"FRoleId.FNumber='ROLE001'\"")
    field_keys: str = Field(default="FPermissionId,FName,FNumber,FObjectType", description="返回字段")
    start_row: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class SequenceQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(default="", description="过滤条件")
    field_keys: str = Field(default="FSequenceRuleId,FName,FNumber,FObjectType,FDescription", description="返回字段")
    start_row: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class NumberRuleQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(default="", description="过滤条件，如 \"FObjectType='SAL_SaleOrder'\"")
    field_keys: str = Field(default="FNumberRuleId,FName,FNumber,FObjectType,FPrefix,FSequenceLength", description="返回字段")
    start_row: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class SystemConfigInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(default="", description="过滤条件，如 \"FConfigKey='MaxUploadSize'\"")
    field_keys: str = Field(default="FConfigId,FConfigKey,FConfigValue,FDescription,FCategory", description="返回字段")
    start_row: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


def _system_query_payload(form_id: str, field_keys: str, filter_string: str, start_row: int, limit: int) -> list:
    return [form_id, {"FieldKeys": field_keys, "FilterString": filter_string, "StartRow": start_row, "Limit": limit}]


async def _post_system(ep_key: str, form_id: str, field_keys: str, filter_string: str, start_row: int, limit: int) -> Any:
    return await _post(ep_key, _system_query_payload(form_id, field_keys, filter_string, start_row, limit))


@mcp.tool(
    name="kingdee_query_user",
    annotations={"title": "查询用户", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_user(params: UserQueryInput) -> str:
    """查询金蝶系统中的用户列表。

    常用 filter_string：
    - 指定用户名: "FUserID.FNumber='user001'"
    - 在岗状态: "FIsActive=1"
    - 指定部门: "FDepartment.FNumber='D001'"

    推荐 field_keys：
    FUserID,FName,FNumber,FDepartment.FName,FIsActive,FCreateDate

    Returns:
        str: JSON 格式的用户列表
    """
    try:
        result = await _post_system("user", "BD_User", params.field_keys, params.filter_string, params.start_row, params.limit)
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_role",
    annotations={"title": "查询角色", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_role(params: RoleQueryInput) -> str:
    """查询金蝶系统中的角色列表。

    常用 filter_string：
    - 指定角色名: "FRoleID.FNumber='admin'"
    - 启用状态: "FIsActive=1"

    推荐 field_keys：
    FRoleID,FName,FNumber,FIsActive,FCreateDate,FDescription

    Returns:
        str: JSON 格式的角色列表
    """
    try:
        result = await _post_system("role", "BD_Role", params.field_keys, params.filter_string, params.start_row, params.limit)
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_permission",
    annotations={"title": "查询权限", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_permission(params: PermissionQueryInput) -> str:
    """查询金蝶系统中的权限列表。

    常用 filter_string：
    - 指定角色: "FRoleId.FNumber='ROLE001'"
    - 指定对象类型: "FObjectType='BD_Material'"

    推荐 field_keys：
    FPermissionId,FName,FNumber,FObjectType,FObjectName,FIsAllow

    Returns:
        str: JSON 格式的权限列表
    """
    try:
        result = await _post_system("permission", "SYS_Permission", params.field_keys, params.filter_string, params.start_row, params.limit)
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_sequence",
    annotations={"title": "查询编码规则", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_sequence(params: SequenceQueryInput) -> str:
    """查询金蝶系统中的编码规则（SequenceRule）列表。

    常用 filter_string：
    - 指定单据类型: "FObjectType='PUR_PurchaseOrder'"
    - 指定编码规则: "FSequenceRuleId.FNumber='SEQ001'"

    推荐 field_keys：
    FSequenceRuleId,FName,FNumber,FObjectType,FDescription,FIsActive

    Returns:
        str: JSON 格式的编码规则列表
    """
    try:
        result = await _post_system("sequence", "SYS_SequenceRule", params.field_keys, params.filter_string, params.start_row, params.limit)
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_number_rule",
    annotations={"title": "查询单据编号规则", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_number_rule(params: NumberRuleQueryInput) -> str:
    """查询金蝶系统中的单据编号规则列表。

    常用 filter_string：
    - 指定单据类型: "FObjectType='SAL_SaleOrder'"
    - 指定规则名: "FNumberRuleId.FNumber='NR001'"

    推荐 field_keys：
    FNumberRuleId,FName,FNumber,FObjectType,FPrefix,FSequenceLength,FDateFormat

    Returns:
        str: JSON 格式的单据编号规则列表
    """
    try:
        result = await _post_system("number_rule", "SYS_NumberRule", params.field_keys, params.filter_string, params.start_row, params.limit)
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_system_config",
    annotations={"title": "查询系统配置", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_system_config(params: SystemConfigInput) -> str:
    """查询金蝶系统中的系统配置参数。

    常用 filter_string：
    - 指定配置项: "FConfigKey='MaxUploadSize'"
    - 指定分类: "FCategory='System'"

    推荐 field_keys：
    FConfigId,FConfigKey,FConfigValue,FDescription,FCategory,FIsActive

    Returns:
        str: JSON 格式的系统配置列表
    """
    try:
        result = await _post_system("sysconfig", "SYS_SystemConfig", params.field_keys, params.filter_string, params.start_row, params.limit)
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


# ─────────────────────────────────────────────
# 元数据查询工具
# ─────────────────────────────────────────────

class FormSearchInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    keyword: str = Field(default="", description="搜索关键词，如'员工'、'采购'、'库存'等，留空返回所有")


class FieldQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(..., description="表单标识，如 BD_Material、PUR_PurchaseOrder")
    entry_key: str = Field(
        default="",
        description="分录/子单头 Key（如 FSaleOrderEntry / FSaleOrderFinance），传入则只返回该分录字段。默认返回主表字段+所有分录概览",
    )
    verbose: bool = Field(
        default=False,
        description="True 时返回所有主表字段；默认仅返回必填字段+关联基础资料字段（base field），其余压缩为名称列表",
    )


@mcp.tool(
    name="kingdee_list_forms",
    annotations={"title": "查询可用表单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_list_forms(params: FormSearchInput) -> str:
    """搜索金蝶系统中可用的表单类型（form_id）。

    不知道 form_id 时，先调用此工具搜索。例如：
    - 输入"员工"返回 BD_Empinfo
    - 输入"采购"返回采购相关的表单列表
    - 留空返回所有常用表单

    Returns:
        str: JSON 格式的表单列表，含 form_id、名称、描述、推荐字段、数据库表名
    """
    keyword = params.keyword.lower()
    results = []

    for form_id, info in FORM_CATALOG.items():
        # 匹配名称、别名或描述
        if not keyword or (
            keyword in info["name"].lower()
            or any(keyword in alias.lower() for alias in info["alias"])
            or info.get("desc", "").startswith(keyword)
        ):
            results.append({
                "form_id": form_id,
                "name": info["name"],
                "alias": info["alias"],
                "desc": info.get("desc", ""),
                "recommended_fields": info["fields"],
                "db_tables": info.get("db_tables", ()),
                "has_business_rules": bool(info.get("business_rules")),
            })

    return _fmt({
        "count": len(results),
        "tip": (
            "使用 form_id 调用 kingdee_query_bills 查询数据，"
            "或调用 kingdee_get_fields 获取完整字段和业务规则"
        ),
        "forms": results
    })


@mcp.tool(
    name="kingdee_get_fields",
    annotations={"title": "获取表单字段及业务规则", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_get_fields(params: FieldQueryInput) -> str:
    """获取指定表单的完整字段信息和业务规则。

    不知道查询哪些字段时，或需要了解表单的业务限制时，先调用此工具。
    本工具会调用金蝶 QueryBusinessInfo 接口拉取真实字段定义（带缓存）。

    返回内容：
    - name/desc/db_tables/business_rules: 来自本地表单目录
    - recommended_fields: 推荐查询字段（精简版，给 LLM 看的）
    - metadata.fields: 所有主表字段（含 caption/type/must）
    - metadata.entries: 所有分录子表及其字段
    - metadata.required_fields: 主表必填字段列表
    - save_template: 自动生成的最小可保存 model 骨架（仅含必填字段）

    字段格式说明：
    - FXxx 是普通字段
    - FXxx.FName 是关联字段取名称（例：FSupplierId.FName）
    - FXxx.FNumber 是关联字段取编码（例：FSupplierId.FNumber）

    Returns:
        str: JSON 格式的字段信息
    """
    form_id = params.form_id
    info = FORM_CATALOG.get(form_id) or {}

    result: dict[str, Any] = {
        "form_id": form_id,
        "name": info.get("name", "未知表单"),
        "desc": info.get("desc", ""),
        "recommended_fields": info.get(
            "fields",
            "FID,FBillNo,FNumber,FName,FDate,FDocumentStatus",
        ),
        "db_tables": info.get("db_tables", ()),
        "business_rules": info.get("business_rules", {}),
        "单据状态枚举": {
            "A": "创建", "B": "审核中", "C": "已审核",
            "D": "重新审核", "Z": "暂存",
        },
        "通用状态枚举": {
            "A": "正常/未关闭", "B": "已关闭/冻结/终止/业务关闭",
        },
    }

    # 调用 QueryBusinessInfo 获取真实字段定义
    try:
        validator = await _get_metadata_validator(form_id)
    except Exception:
        validator = None

    if not (validator and validator.fields):
        result["metadata_tip"] = (
            "QueryBusinessInfo 未返回元数据，已退回本地目录字段。"
            "若需完整字段，请确认服务连通和该表单存在。"
        )
        return _fmt(result)

    # 分离主表字段 vs 分录
    main_fields = []
    entries: dict[str, FieldDef] = {}
    required_main: List[str] = []
    for name, fd in validator.fields.items():
        if fd.is_entry:
            entries[name] = fd
        else:
            main_fields.append(fd)
            if fd.must_input:
                required_main.append(fd.name)

    def _slim(fd: FieldDef) -> dict:
        d = {"name": fd.name, "caption": fd.caption}
        if fd.must_input:
            d["must"] = True
        if fd.field_type and fd.field_type.startswith("BaseField->"):
            d["lookup"] = fd.field_type.split("->", 1)[1]
        return d

    # 模式 1: 钻取指定分录
    if params.entry_key:
        ent = entries.get(params.entry_key)
        if ent is None:
            # 也可能是用户传了主表名
            result["error"] = f"entry_key '{params.entry_key}' 不存在，可用 entry_key: {list(entries.keys())}"
            return _fmt(result)
        result["entry"] = {
            "key": ent.name,
            "caption": ent.caption,
            "field_count": len(ent.children),
            "required": [c.name for c in ent.children if c.must_input],
            "fields": [_slim(c) for c in ent.children],
        }
        return _fmt(result)

    # 模式 2: 概览（默认）
    # 主表：默认仅返回必填 + 关联基础资料字段；verbose=True 返回全部
    if params.verbose:
        main_returned = [_slim(fd) for fd in main_fields]
        omitted = 0
    else:
        important = [
            fd for fd in main_fields
            if fd.must_input or (fd.field_type or "").startswith("BaseField->")
        ]
        main_returned = [_slim(fd) for fd in important]
        omitted = len(main_fields) - len(important)

    entries_summary = {}
    for name, ent in entries.items():
        entries_summary[name] = {
            "caption": ent.caption,
            "field_count": len(ent.children),
            "required": [c.name for c in ent.children if c.must_input],
        }

    result["metadata"] = {
        "source": "QueryBusinessInfo",
        "main_field_count": len(main_fields),
        "main_required_count": len(required_main),
        "main_required_fields": required_main,
        "main_fields_returned": len(main_returned),
        "main_fields_omitted_non_required": omitted,
        "main_fields": main_returned,
        "entry_count": len(entries),
        "entries": entries_summary,
        "tip": (
            "传 entry_key='<分录Key>' 钻取分录字段；"
            "传 verbose=true 返回所有主表字段"
        ),
    }

    # 生成 save 模板骨架
    def _placeholder(fd: FieldDef) -> Any:
        ftype = (fd.field_type or "").lower()
        if ftype.startswith("basefield->"):
            return {"FNumber": ""}
        # FieldType 数字编码常见映射（来自 ElementType 经验值）
        ftk = fd.field_type_key or ""
        if any(x in ftype or x in fd.name.lower() for x in ("date",)):
            return "YYYY-MM-DD"
        if any(x in fd.name.lower() for x in ("qty", "price", "amount", "rate")):
            return 0
        if ftk in ("232", "233"):  # decimal
            return 0
        return ""

    template: dict[str, Any] = {}
    for fd in main_fields:
        if fd.must_input:
            template[fd.name] = _placeholder(fd)
    for name, ent in entries.items():
        required_children = [c for c in ent.children if c.must_input]
        if required_children:
            row = {c.name: _placeholder(c) for c in required_children}
            template[name] = [row]
    if template:
        result["save_template"] = template

    return _fmt(result)


# ─────────────────────────────────────────────
# 审批流工具
# ─────────────────────────────────────────────

class WorkflowQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(default="", description="单据类型，如 ER_ExpenseReimburse（费用报销单），留空查询所有")
    status: str = Field(default="pending", description="状态：pending(待审批)、approved(已通过)、rejected(已驳回)、all(全部)")
    limit: int = Field(default=20, ge=1, le=100, description="返回数量")


class WorkflowActionInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(..., description="单据类型，如 ER_ExpenseReimburse")
    bill_id: str = Field(..., description="单据内码 FID")
    action: str = Field(..., description="操作：approve(通过)、reject(驳回)")
    opinion: str = Field(default="", description="审批意见")


class WorkflowStatusInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(..., description="单据类型")
    bill_id: str = Field(..., description="单据内码 FID")


@mcp.tool(
    name="kingdee_query_pending_approvals",
    annotations={"title": "查询待审批单据", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_pending_approvals(params: WorkflowQueryInput) -> str:
    """查询待审批的单据列表。

    查询当前处于审批中状态（已提交、待审核）的单据。

    Returns:
        str: JSON 格式的待审批单据列表
    """
    try:
        # 根据状态筛选
        # 金蝶单据状态: A=创建, B=审核中, C=已审核, D=重新审核, Z=暂存
        status_filter = ""
        if params.status == "pending":
            status_filter = "FDocumentStatus IN ('A', 'B', 'D')"  # 待审批: 创建/审核中/重新审核
        elif params.status == "approved":
            status_filter = "FDocumentStatus = 'C'"  # 已审核
        elif params.status == "rejected":
            status_filter = "FDocumentStatus = 'D'"  # 重新审核（相当于驳回）
        else:
            status_filter = "1=1"

        # 如果指定了表单类型
        if params.form_id:
            form_ids = [params.form_id]
        else:
            # 默认查询常见需要审批的单据
            form_ids = [
                "PUR_PurchaseOrder",     # 采购订单
                "SAL_SaleOrder",         # 销售订单
                "STK_InStock",           # 采购入库单
            ]

        all_results = []
        for fid in form_ids:
            info = FORM_CATALOG.get(fid, {"name": fid})
            # 使用基础字段，避免字段不存在的问题
            fields = "FID,FBillNo,FDate,FDocumentStatus"

            payload = [fid, {
                "FormId": fid,
                "FieldKeys": fields,
                "FilterString": status_filter,
                "OrderString": "FDate DESC",
                "TopRowCount": params.limit
            }]

            try:
                result = await _post("query", payload)
                rows = _rows(result)
                if rows:
                    all_results.append({
                        "form_id": fid,
                        "form_name": info.get("name", fid),
                        "count": len(rows),
                        "data": rows
                    })
            except Exception:
                continue

        return _fmt({
            "status_filter": params.status,
            "total_forms": len(all_results),
            "results": all_results
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_workflow_status",
    annotations={"title": "查询单据审批状态", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_workflow_status(params: WorkflowStatusInput) -> str:
    """查询单据的审批流状态。

    返回单据当前的审批状态和单据详情。

    Returns:
        str: JSON 格式的审批状态信息
    """
    try:
        # 查询单据详情
        result = await _post("view", [params.form_id, {"Id": params.bill_id}])

        if not result:
            return _fmt({"error": "单据不存在"})

        # 提取状态信息
        bill_data = result.get("Result", {}).get("Result", result)

        # 单据状态映射
        status_map = {
            "A": "创建",
            "B": "审核中",
            "C": "已审核",
            "D": "重新审核",
            "Z": "暂存"
        }

        doc_status = bill_data.get("FDocumentStatus", "")

        return _fmt({
            "form_id": params.form_id,
            "bill_id": params.bill_id,
            "document_status": doc_status,
            "status_name": status_map.get(doc_status, "未知"),
            "bill_no": bill_data.get("FBillNo", ""),
            "bill_data": bill_data
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_workflow_approve",
    annotations={"title": "审批通过", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_workflow_approve(params: WorkflowActionInput) -> str:
    """审批通过或驳回单据。

    - approve: 审核通过（待审核 → 已审核）
    - reject:  驳回（已审核 → 反审核回到待审核状态）
    - 返回结构化结果，包含 success / next_action 字段

    Returns:
        str: JSON，含 success / action / bill_id 字段
    """
    try:
        if params.action == "approve":
            result = await _post_raw("audit", params.form_id, {"Ids": params.bill_id})
            action_name = "审批通过"
        elif params.action == "reject":
            result = await _post_raw("unaudit", params.form_id, {"Ids": params.bill_id})
            action_name = "审批驳回"
        else:
            return _fmt({"error": f"不支持的操作: {params.action}"})

        status_data = _result_status(result, "audit" if params.action == "approve" else "unaudit")
        status_data["action"] = action_name
        status_data["bill_id"] = params.bill_id
        if params.opinion:
            status_data["opinion"] = params.opinion
        return _fmt(status_data)
    except Exception as e:
        return _err(e, op=params.action)


@mcp.tool(
    name="kingdee_query_expense_reimburse",
    annotations={"title": "查询费用报销单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_expense_reimburse(params: QueryInput) -> str:
    """查询费用报销单。

    专门用于查询费用报销单据，支持按状态、金额、日期筛选。

    Returns:
        str: JSON 格式的费用报销单列表
    """
    try:
        form_id = "ER_ExpenseReimburse"
        field_keys = params.field_keys or "FID,FBillNo,FDate,FDocumentStatus,FApplicantId.FName,FTotalReimAmount,FDescription"

        payload = [form_id, {
            "FormId": form_id,
            "FieldKeys": field_keys,
            "FilterString": params.filter_string or "",
            "OrderString": params.order_string or "FDate DESC",
            "TopRowCount": params.limit,
            "StartRow": params.start_row
        }]

        result = await _post("query", payload)
        rows = _rows(result)

        return _fmt({
            "form_id": form_id,
            "form_name": "费用报销单",
            "start_row": params.start_row,
            "count": len(rows),
            "has_more": len(rows) >= params.limit,
            "data": rows
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_loan_balance",
    annotations={"title": "查询借款余额", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_loan_balance(params: QueryInput) -> str:
    """查询历史借款余额（人人报销域）。

    对应金蝶 ApiDoc「人人报销 → 历史借款余额」模块，FormId: ER_HistoricalLoanBalance。
    用于查询员工/部门的借款余额快照，支持按状态、申请人、日期筛选。

    ⚠️ 环境注意：该单据在部分账套（如某测试账套 <ACCT_ID>）未启用，
    kingdee_get_fields 会返回「未知表单」。本工具代码已就绪，待目标账套启用该模块后即可连真机使用；
    字段 Key 以金蝶标准元数据为准，若实测报「字段不存在」请先用 kingdee_get_fields 复核。

    推荐 field_keys：
    FID,FBillNo,FDate,FDocumentStatus,FApplicantId.FName,FEmployeeId.FName,FLoanAmount,FRepaidAmount,FUnRepayAmount
    """
    try:
        form_id = "ER_HistoricalLoanBalance"
        field_keys = params.field_keys or "FID,FBillNo,FDate,FDocumentStatus,FApplicantId.FName,FEmployeeId.FName,FLoanAmount,FRepaidAmount,FUnRepayAmount"

        payload = [form_id, {
            "FormId": form_id,
            "FieldKeys": field_keys,
            "FilterString": params.filter_string or "",
            "OrderString": params.order_string or "FDate DESC",
            "TopRowCount": params.limit,
            "StartRow": params.start_row
        }]

        result = await _post("query", payload)
        rows = _rows(result)

        return _fmt({
            "form_id": form_id,
            "form_name": "历史借款余额",
            "start_row": params.start_row,
            "count": len(rows),
            "has_more": len(rows) >= params.limit,
            "data": rows,
            "env_note": "目标账套若未启用 ER_HistoricalLoanBalance，查询会返回空或报错，需启用模块后使用"
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_sales_outstock",
    annotations={"title": "查询销售出库单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_sales_outstock(params: QueryInput) -> str:
    """查询销售出库单（发货单）。

    对应金蝶 ApiDoc 销售管理域「销售出库」模块，FormId: SAL_OUTSTOCK。
    用于查询已发货/出库的明细，支持按客户、仓库组织、日期、单据状态筛选。

    ⚠️ 字段 Key 警示（真机实测，2026-08-07）：
    本环境客户字段的元数据 Key 是 **FCustomerID**（大写 ID 后缀），并非 SAL_SaleOrder
    常见的 FCustId，也不是 kingdee_list_forms 推荐的 FCustId。直接传 FCustId 会报
    「元数据中标识为FCustId的字段不存在」。字段 Key 一律以 kingdee_get_fields 元数据为准。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定客户: "FCustomerID.FNumber='C001'"
    - 日期区间: "FDate>='2026-05-01' and FDate<='2026-05-31'"

    推荐 field_keys（已按本环境元数据校验可用）：
    FID,FBillNo,FDate,FDocumentStatus,FCustomerID.FName,FStockOrgId.FName
    """
    try:
        form_id = "SAL_OUTSTOCK"
        field_keys = params.field_keys or "FID,FBillNo,FDate,FDocumentStatus,FCustomerID.FName,FStockOrgId.FName"

        payload = [form_id, {
            "FormId": form_id,
            "FieldKeys": field_keys,
            "FilterString": params.filter_string or "",
            "OrderString": params.order_string or "FDate DESC",
            "TopRowCount": params.limit,
            "StartRow": params.start_row
        }]

        result = await _post("query", payload)
        rows = _rows(result)

        return _fmt({
            "form_id": form_id,
            "form_name": "销售出库单",
            "start_row": params.start_row,
            "count": len(rows),
            "has_more": len(rows) >= params.limit,
            "data": rows
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_delivery_notice",
    annotations={"title": "查询发货通知单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_delivery_notice(params: QueryInput) -> str:
    """查询发货通知单。

    对应金蝶 ApiDoc 销售管理域「发货通知」模块，FormId: SAL_DELIVERYNOTICE。
    用于查询待发货/已发货通知单及其客户信息，支持按客户、日期、单据状态筛选。

    ⚠️ 字段 Key 警示（真机实测，范探源已验证）：
    本账套客户字段的元数据 Key 是 **FCustomerID**（大写 ID 后缀）。误用 FCustId 会报
    「元数据中标识为FCustId的字段不存在」——本环境的 FCustId 在元数据中不存在，切勿改回 FCustId。
    字段 Key 一律以 kingdee_get_fields 元数据为准。

    ⚠️ 动作范围说明：标准保存/提交/审核动作已由通用 kingdee_save_bill / kingdee_submit_bills /
    kingdee_audit_bills 等按 FormId 参数化覆盖，本工具仅做查询，不负责写操作。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定客户: "FCustomerID.FNumber='C001'"
    - 日期区间: "FDate>='2026-05-01' and FDate<='2026-05-31'"

    推荐 field_keys（已按本环境元数据校验可用）：
    FID,FBillNo,FDate,FDocumentStatus,FCustomerID.FName
    """
    try:
        form_id = "SAL_DELIVERYNOTICE"
        field_keys = params.field_keys or "FID,FBillNo,FDate,FDocumentStatus,FCustomerID.FName"

        payload = [form_id, {
            "FormId": form_id,
            "FieldKeys": field_keys,
            "FilterString": params.filter_string or "",
            "OrderString": params.order_string or "FDate DESC",
            "TopRowCount": params.limit,
            "StartRow": params.start_row
        }]

        result = await _post("query", payload)
        rows = _rows(result)

        return _fmt({
            "form_id": form_id,
            "form_name": "发货通知单",
            "start_row": params.start_row,
            "count": len(rows),
            "has_more": len(rows) >= params.limit,
            "data": rows
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_stock_in",
    annotations={"title": "查询采购入库单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_stock_in(params: QueryInput) -> str:
    """查询采购入库单。

    对应金蝶 ApiDoc 库存管理域「采购入库」模块，FormId: STK_InStock。
    用于查询已完成/在途的采购入库单及其供应商信息，支持按供应商、仓库、日期、单据状态筛选。

    ⚠️ 字段 Key 警示（真机实测，范探源已验证）：
    本单据业务伙伴是**供应商**，字段 Key 用 **FSupplierId**（注意与销售类单据的 FCustId /
    FCustomerID 不同，采购入库单的客户字段并不存在）。误用 FCustId 会报「字段不存在」。
    字段 Key 一律以 kingdee_get_fields 元数据为准。

    ⚠️ 动作范围说明：标准保存/提交/审核动作已由通用 kingdee_save_bill / kingdee_submit_bills /
    kingdee_audit_bills 等按 FormId 参数化覆盖，本工具仅做查询，不负责写操作。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定供应商: "FSupplierId.FNumber='V001'"
    - 日期区间: "FDate>='2026-05-01' and FDate<='2026-05-31'"

    推荐 field_keys（已按本环境元数据校验可用）：
    FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName
    """
    try:
        form_id = "STK_InStock"
        field_keys = params.field_keys or "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName"

        payload = [form_id, {
            "FormId": form_id,
            "FieldKeys": field_keys,
            "FilterString": params.filter_string or "",
            "OrderString": params.order_string or "FDate DESC",
            "TopRowCount": params.limit,
            "StartRow": params.start_row
        }]

        result = await _post("query", payload)
        rows = _rows(result)

        return _fmt({
            "form_id": form_id,
            "form_name": "采购入库单",
            "start_row": params.start_row,
            "count": len(rows),
            "has_more": len(rows) >= params.limit,
            "data": rows
        })
    except Exception as e:
        return _err(e)


# ─────────────────────────────────────────────
# 资产管理工具
# ─────────────────────────────────────────────

@mcp.tool(name="kingdee_query_fixed_asset", annotations={"title": "查询固定资产", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
async def kingdee_query_fixed_asset(params: QueryInput) -> str:
    """查询固定资产卡片主数据（FA_FAGet / BD_MainData，formId: FA）。
    固定资产是企业长期使用的有形资产，如房屋、机器设备、运输工具等。
    支持按资产编号、名称、状态、使用部门等条件筛选。
    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定资产编号: "FNumber='FA001'"
    - 指定使用部门: "FUseDeptId.FNumber='D001'"
    - 在用资产: "FStatus='USING'"
    推荐 field_keys：
    FID,FNumber,FName,FAssetSource,FSpecification,FUsedPeriod,FOriginalAmount,FDepreciateRate,FUseDeptId.FName,FDocumentStatus,FStatus
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" else "FID,FNumber,FName,FAssetSource,FSpecification,FUsedPeriod,FOriginalAmount,FDepreciateRate,FUseDeptId.FName,FDocumentStatus,FStatus"
        result = await _post("query", _query_payload("FA_FAGet", fk, params.filter_string, params.order_string, params.start_row, params.limit))
        return _fmt({"form_id": "FA_FAGet", "count": len(_rows(result)), "data": _rows(result)})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_query_asset_card", annotations={"title": "查询资产卡片", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
async def kingdee_query_asset_card(params: QueryInput) -> str:
    """查询资产卡片（FA_FAGet 或子单据）。
    资产卡片是固定资产的详细记录，包含原值、累计折旧、净值、卡片状态等信息。
    常用 filter_string：
    - 指定资产编号: "FNumber='FA001'"
    - 指定保管人: "FCustodian.FNumber='EMP001'"
    - 已计提折旧: "FTotalDepreciate>0"
    推荐 field_keys：
    FID,FNumber,FName,FAssetSource,FOriginalAmount,FTotalDepreciate,FNetAmount,FDepreciateMonth,FUsefulLife,FSalvageValue,FCustodian.FName
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" else "FID,FNumber,FName,FAssetSource,FOriginalAmount,FTotalDepreciate,FNetAmount,FDepreciateMonth,FUsefulLife,FSalvageValue,FCustodian.FName"
        result = await _post("query", _query_payload("FA_FAGet", fk, params.filter_string, params.order_string, params.start_row, params.limit))
        return _fmt({"form_id": "FA_FAGet", "count": len(_rows(result)), "data": _rows(result)})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_query_asset_depreciation", annotations={"title": "查询资产折旧记录", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
async def kingdee_query_asset_depreciation(params: QueryInput) -> str:
    """查询资产折旧记录（FA_DepreciationBill）。
    折旧记录是固定资产计提折旧的明细，反映每月折旧费用、累计折旧、净值变化。
    常用 filter_string：
    - 指定期间: "FYear=2024 and FPeriod=3"
    - 指定资产: "FAssetId.FNumber='FA001'"
    推荐 field_keys：
    FID,FYear,FPeriod,FAssetId.FNumber,FAssetId.FName,FDepreciateDeptId.FName,FDepreciateAmount,FOriginalAmount,FTotalDepreciate,FNetAmount
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" else "FID,FYear,FPeriod,FAssetId.FNumber,FAssetId.FName,FDepreciateDeptId.FName,FDepreciateAmount,FOriginalAmount,FTotalDepreciate,FNetAmount"
        result = await _post("query", _query_payload("FA_DepreciationBill", fk, params.filter_string, params.order_string, params.start_row, params.limit))
        return _fmt({"form_id": "FA_DepreciationBill", "count": len(_rows(result)), "data": _rows(result)})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_save_asset", annotations={"title": "新增或修改固定资产", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False})
async def kingdee_save_asset(params: SaveInput) -> str:
    """新增或修改固定资产（FA_FAGet）。
    固定资产新建后状态为"草稿"，需提交+审核后才生效。
    修改已审核资产需要反审核后才能操作。
    """
    try:
        result = await _post("save", [params.form_id, {"Model": params.model, "NeedUpdateFields": params.need_update_fields, "IsDeleteEntry": params.is_delete_entry}])
        return _fmt(_result_status(result, "save"))
    except Exception as e:
        return _err(e, op="save")


@mcp.tool(name="kingdee_query_asset_transfer", annotations={"title": "查询资产调拨单", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
async def kingdee_query_asset_transfer(params: QueryInput) -> str:
    """查询资产调拨单（FA_Transfer）。
    资产调拨记录固定资产在部门或使用人之间的转移。
    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定资产: "FAssetId.FNumber='FA001'"
    - 原使用部门: "FOldDeptId.FNumber='D001'"
    推荐 field_keys：
    FID,FBillNo,FTransferDate,FDocumentStatus,FAssetId.FNumber,FAssetId.FName,FOldDeptId.FName,FNewDeptId.FName,FTransferReason
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" else "FID,FBillNo,FTransferDate,FDocumentStatus,FAssetId.FNumber,FAssetId.FName,FOldDeptId.FName,FNewDeptId.FName,FTransferReason"
        result = await _post("query", _query_payload("FA_Transfer", fk, params.filter_string, params.order_string, params.start_row, params.limit))
        return _fmt({"form_id": "FA_Transfer", "count": len(_rows(result)), "data": _rows(result)})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_query_asset_scrape", annotations={"title": "查询资产报废单", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
async def kingdee_query_asset_scrape(params: QueryInput) -> str:
    """查询资产报废单（FA_Scrape）。
    资产报废记录固定资产的处置，包括正常报废、提前报废、毁损等。
    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定资产: "FAssetId.FNumber='FA001'"
    - 报废类型: "FScrapeType='NORMAL'"
    推荐 field_keys：
    FID,FBillNo,FScrapeDate,FDocumentStatus,FAssetId.FNumber,FAssetId.FName,FOriginalAmount,FTotalDepreciate,FNetAmount,FScrapeType,FHandleMethod
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" else "FID,FBillNo,FScrapeDate,FDocumentStatus,FAssetId.FNumber,FAssetId.FName,FOriginalAmount,FTotalDepreciate,FNetAmount,FScrapeType,FHandleMethod"
        result = await _post("query", _query_payload("FA_Scrape", fk, params.filter_string, params.order_string, params.start_row, params.limit))
        return _fmt({"form_id": "FA_Scrape", "count": len(_rows(result)), "data": _rows(result)})
    except Exception as e:
        return _err(e)


# ─────────────────────────────────────────────
# SCM 供应链工具
# ─────────────────────────────────────────────

@mcp.tool(
    name="kingdee_query_purchase_requisitions",
    annotations={"title": "查询采购申请单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_purchase_requisitions(params: QueryInput) -> str:
    """查询采购申请单（PUR_Requisition）列表。

    采购申请单是采购流程的起点，用于向采购部门提出物料或服务采购需求。
    申请单可下推生成采购订单、采购询价单等。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定申请人: "FApplicantId.FNumber='EMP001'"
    - 指定申请部门: "FRequestDeptId.FNumber='D001'"

    推荐 field_keys：
    FID,FBillNo,FDate,FDocumentStatus,FApplicantId.FName,FRequestDeptId.FName,FTotalAmount

    Returns:
        str: JSON 格式的采购申请单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FID,FBillNo,FDate,FDocumentStatus,FApplicantId.FName,FRequestDeptId.FName"
        result = await _post("query", _query_payload(
            "PUR_Requisition", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_quality_inspections",
    annotations={"title": "查询来料检验单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_quality_inspections(params: QueryInput) -> str:
    """查洵来料检验单（QIS_InspectBill/IQC）列表。

    来料检验单用于对采购物料进行质量检验，判断是否允许入库。

    常用 filter_string：
    - 已检验: "FDocumentStatus='C'"
    - 检验结果-合格: "FResult='1'" 或 "FPassQty>0"
    - 检验结果-不合格: "FFailQty>0"

    推荐 field_keys：
    FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FMaterialId.FName,FPassQty,FFailQty,FInspectTypeId.FName

    Returns:
        str: JSON 格式的来料检验单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FMaterialId.FName,FPassQty,FFailQty"
        result = await _post("query", _query_payload(
            "QIS_InspectBill", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_stock_transfer_apply",
    annotations={"title": "查询调拨申请单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_stock_transfer_apply(params: QueryInput) -> str:
    """查询调拨申请单（STK_TransferApply）列表。

    调拨申请单用于申请仓库之间物料的转移，经审核后可下推生成调拨单。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定调出仓库: "FSendStockId.FNumber='WH01'"
    - 指定调入仓库: "FReceiveStockId.FNumber='WH02'"

    推荐 field_keys：
    FID,FBillNo,FDate,FDocumentStatus,FSendStockId.FName,FReceiveStockId.FName

    Returns:
        str: JSON 格式的调拨申请单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FID,FBillNo,FDate,FDocumentStatus,FSendStockId.FName,FReceiveStockId.FName"
        result = await _post("query", _query_payload(
            "STK_TransferApply", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


# ─────────────────────────────────────────────
# 审计合规工具（Audit & Compliance）
# ─────────────────────────────────────────────

class AuditLogInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(default="", description="单据类型，如 PUR_PurchaseOrder（留空查询所有）")
    bill_id: str = Field(default="", description="单据内码 FID（精确查询）")
    bill_no: str = Field(default="", description="单据编号，支持模糊查询")
    user_name: str = Field(default="", description="审核人，支持模糊查询")
    start_date: str = Field(default="", description="开始日期，格式 YYYY-MM-DD")
    end_date: str = Field(default="", description="结束日期，格式 YYYY-MM-DD")
    result: str = Field(default="", description="审核结果：pass(通过)、reject(驳回)、cancel(取消)、all(全部)")
    filter_string: str = Field(default="", description="额外的过滤条件（Kingdee 查询语法）")
    order_string: str = Field(default="FCREATEDATE DESC", description="排序条件")
    start_row: int = Field(default=0, ge=0, description="分页起始行")
    limit: int = Field(default=50, ge=1, le=2000, description="每页条数，最大2000")


class ChangeLogInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(default="", description="单据类型，如 PUR_PurchaseOrder")
    bill_id: str = Field(default="", description="单据内码 FID")
    bill_no: str = Field(default="", description="单据编号，支持模糊查询")
    user_name: str = Field(default="", description="修改人，支持模糊查询")
    start_date: str = Field(default="", description="开始日期，格式 YYYY-MM-DD")
    end_date: str = Field(default="", description="结束日期，格式 YYYY-MM-DD")
    field_name: str = Field(default="", description="字段名称，如 FQty、FPrice 等")
    filter_string: str = Field(default="", description="额外的过滤条件（Kingdee 查询语法）")
    order_string: str = Field(default="FCREATEDATE DESC", description="排序条件")
    start_row: int = Field(default=0, ge=0, description="分页起始行")
    limit: int = Field(default=50, ge=1, le=2000, description="每页条数，最大2000")


class ApprovalFlowInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(..., description="单据类型，如 PUR_PurchaseOrder")
    bill_id: str = Field(default="", description="单据内码 FID（留空查询该类型所有单据的审批流）")
    bill_no: str = Field(default="", description="单据编号（与 bill_id 二选一）")
    status: str = Field(default="all", description="审批状态：pending(进行中)、approved(已完成)、rejected(已驳回)、all(全部)")
    start_date: str = Field(default="", description="开始日期，格式 YYYY-MM-DD")
    end_date: str = Field(default="", description="结束日期，格式 YYYY-MM-DD")
    filter_string: str = Field(default="", description="额外的过滤条件（Kingdee 查询语法）")
    order_string: str = Field(default="FCREATEDATE DESC", description="排序条件")
    start_row: int = Field(default=0, ge=0, description="分页起始行")
    limit: int = Field(default=50, ge=1, le=2000, description="每页条数，最大2000")


class PermissionChangeInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    user_name: str = Field(default="", description="用户名称，支持模糊查询")
    target_type: str = Field(default="", description="授权对象类型：User/Role/Position 等")
    object_type: str = Field(default="", description="被授权对象类型：Form/Bill/Report 等")
    object_name: str = Field(default="", description="被授权对象名称")
    action: str = Field(default="", description="操作类型：Grant/Revoke/Modify 等")
    start_date: str = Field(default="", description="开始日期，格式 YYYY-MM-DD")
    end_date: str = Field(default="", description="结束日期，格式 YYYY-MM-DD")
    filter_string: str = Field(default="", description="额外的过滤条件（Kingdee 查询语法）")
    order_string: str = Field(default="FCREATEDATE DESC", description="排序条件")
    start_row: int = Field(default=0, ge=0, description="分页起始行")
    limit: int = Field(default=50, ge=1, le=2000, description="每页条数，最大2000")


class DataBackupInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    backup_type: str = Field(default="", description="备份类型：Full(完整)、Incremental(增量)、Config(配置) 等")
    status: str = Field(default="", description="备份状态：Success/Failed/Restore 等")
    operator: str = Field(default="", description="操作人，支持模糊查询")
    start_date: str = Field(default="", description="开始日期，格式 YYYY-MM-DD")
    end_date: str = Field(default="", description="结束日期，格式 YYYY-MM-DD")
    filter_string: str = Field(default="", description="额外的过滤条件（Kingdee 查询语法）")
    order_string: str = Field(default="FCREATEDATE DESC", description="排序条件")
    start_row: int = Field(default=0, ge=0, description="分页起始行")
    limit: int = Field(default=50, ge=1, le=2000, description="每页条数，最大2000")


class OperationLogInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    user_name: str = Field(default="", description="操作用户名，支持模糊查询")
    start_date: str = Field(default="", description="开始日期，格式 YYYY-MM-DD")
    end_date: str = Field(default="", description="结束日期，格式 YYYY-MM-DD")
    operate_type: str = Field(default="", description="操作类型，如 Save/Submit/Audit/Delete/View 等")
    bill_no: str = Field(default="", description="关联单据号，支持模糊查询")
    form_name: str = Field(default="", description="表单名称，如 采购订单、销售订单 等")
    filter_string: str = Field(default="", description="额外的过滤条件（Kingdee 查询语法）")
    order_string: str = Field(default="FDATETIME DESC", description="排序条件")
    start_row: int = Field(default=0, ge=0, description="分页起始行")
    limit: int = Field(default=50, ge=1, le=2000, description="每页条数，最大2000")


@mcp.tool(
    name="kingdee_query_audit_log",
    annotations={"title": "查询审计日志", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_audit_log(params: AuditLogInput) -> str:
    """查询金蝶云星空的审计日志（BOS_AuditLog）。

    记录单据的审核操作：谁在什么时候审核了哪张单据、审核结果是什么。
    用于合规审计、审批追溯、反舞弊检查。

    推荐场景：
    - 合规要求：保留所有审核操作的审计轨迹
    - 问题排查：某张单据的审核历史
    - 责任追溯：谁在什么时间通过了/驳回了审批

    返回字段说明：
    - FCREATEDATE: 审核时间
    - FCREATORID: 审核人
    - FOBJECTID: 单据内码
    - FFORMID: 单据类型
    - FAUDITRESULT: 审核结果（通过/驳回/取消）
    - FMEMO: 审核意见

    Returns:
        str: JSON 格式的审计日志列表
    """
    try:
        conditions = []
        if params.form_id:
            conditions.append(f"FFORMID = '{params.form_id}'")
        if params.bill_id:
            conditions.append(f"FOBJECTID = '{params.bill_id}'")
        if params.bill_no:
            conditions.append(f"FOBJECTNO like '%{_escape_sql_like(params.bill_no)}%'")
        if params.user_name:
            conditions.append(f"FCREATORID like '%{_escape_sql_like(params.user_name)}%'")
        if params.start_date:
            conditions.append(f"FCREATEDATE > '{params.start_date} 00:00:00'")
        if params.end_date:
            conditions.append(f"FCREATEDATE < '{params.end_date} 23:59:59'")
        if params.result and params.result != "all":
            result_map = {"pass": "通过", "reject": "驳回", "cancel": "取消"}
            result_val = result_map.get(params.result, params.result)
            conditions.append(f"FAUDITRESULT like '%{result_val}%'")
        if params.filter_string:
            conditions.append(params.filter_string)

        filter_str = " and ".join(conditions) if conditions else ""

        result = await _post("query", _query_payload(
            "BOS_AuditLog",
            "FID,FCREATEDATE,FCREATORID,FOBJECTID,FFORMID,FOBJECTNO,FAUDITRESULT,FMEMO",
            filter_str,
            params.order_string,
            params.start_row,
            params.limit
        ))
        rows = _rows(result)

        return _fmt({
            "form_id": "BOS_AuditLog",
            "count": len(rows),
            "has_more": len(rows) == params.limit,
            "filter_summary": {
                "form_id": params.form_id or "全部",
                "bill_id": params.bill_id,
                "bill_no": params.bill_no,
                "user_name": params.user_name,
                "date_range": f"{params.start_date or '~'} ~ {params.end_date or '至今'}",
                "result": params.result or "全部",
            },
            "data": rows,
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_operation_logs",
    annotations={"title": "查询操作日志", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_operation_logs(params: OperationLogInput) -> str:
    """查询金蝶云星空的上机操作日志（BOS_OperateLog）。

    记录用户在系统中的所有操作：登录、登出、进入业务对象、业务操作等。
    用于安全审计、故障排查、操作追溯。

    推荐场景：
    - 排查某张单据是谁在什么时候操作的
    - 安全审计：检查异常登录或批量操作
    - 合规要求：追溯敏感操作记录

    返回字段说明：
    - FDATETIME: 操作时间
    - FUSERID: 操作用户
    - FCOMPUTERNAME: 机器名称
    - FCLIENTIP: 客户端IP
    - FENVIRONMENT: 操作场景（0=登入系统, 1=进入业务对象, 3=业务操作, 4=登出系统）
    - FOPERATENAME: 操作名称（登录/单据查询/批量保存等）
    - FDESCRIPTION: 操作描述
    - FInterId: 对象内码（关联单据号）
    - FTimeConsuming: 耗时(毫秒)
    - FClientType: 客户端类型

    Returns:
        str: JSON 格式的操作日志列表
    """
    try:
        conditions = []
        if params.user_name:
            conditions.append(f"FUSERID like '%{_escape_sql_like(params.user_name)}%'")
        if params.start_date:
            conditions.append(f"FDATETIME > '{params.start_date} 00:00:00'")
        if params.end_date:
            conditions.append(f"FDATETIME < '{params.end_date} 23:59:59'")
        if params.operate_type:
            conditions.append(f"FOPERATENAME like '%{_escape_sql_like(params.operate_type)}%'")
        if params.bill_no:
            conditions.append(f"FInterId like '%{_escape_sql_like(params.bill_no)}%'")
        if params.form_name:
            conditions.append(f"FDESCRIPTION like '%{_escape_sql_like(params.form_name)}%'")
        if params.filter_string:
            conditions.append(params.filter_string)

        filter_str = " and ".join(conditions) if conditions else ""

        result = await _post("query", _query_payload(
            "BOS_OperateLog",
            "FID,FDATETIME,FUSERID,FCOMPUTERNAME,FCLIENTIP,FENVIRONMENT,FOPERATENAME,FDESCRIPTION,FInterId,FTimeConsuming,FClientType",
            filter_str,
            params.order_string,
            params.start_row,
            params.limit
        ))
        rows = _rows(result)

        date_range = f"{params.start_date or '~'} ~ {params.end_date or '至今'}" if params.start_date or params.end_date else "全部"

        return _fmt({
            "form_id": "BOS_OperateLog",
            "count": len(rows),
            "has_more": len(rows) == params.limit,
            "filter_summary": {
                "user_name": params.user_name,
                "date_range": date_range,
                "operate_type": params.operate_type or "全部",
                "bill_no": params.bill_no,
            },
            "data": rows,
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_change_log",
    annotations={"title": "查询变更记录", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_change_log(params: ChangeLogInput) -> str:
    """查询金蝶云星空的单据变更记录（BOS_ModifyLog）。

    记录单据字段的修改历史：谁在什么时候修改了什么字段、从什么值改成了什么值。
    用于数据变更追溯、合规审计、问题排查。

    推荐场景：
    - 数据治理：追踪关键字段的变更历史
    - 问题排查：某张单据的修改记录
    - 合规要求：保留重要数据的修改轨迹

    返回字段说明：
    - FCREATEDATE: 修改时间
    - FCREATORID: 修改人
    - FOBJECTID: 单据内码
    - FFIELDNAME: 字段名称
    - FOLDVALUE: 修改前的值
    - FNEWVALUE: 修改后的值

    Returns:
        str: JSON 格式的变更记录列表
    """
    try:
        conditions = []
        if params.form_id:
            conditions.append(f"FFORMID = '{params.form_id}'")
        if params.bill_id:
            conditions.append(f"FOBJECTID = '{params.bill_id}'")
        if params.bill_no:
            conditions.append(f"FOBJECTNO like '%{_escape_sql_like(params.bill_no)}%'")
        if params.user_name:
            conditions.append(f"FCREATORID like '%{_escape_sql_like(params.user_name)}%'")
        if params.start_date:
            conditions.append(f"FCREATEDATE > '{params.start_date} 00:00:00'")
        if params.end_date:
            conditions.append(f"FCREATEDATE < '{params.end_date} 23:59:59'")
        if params.field_name:
            conditions.append(f"FFIELDNAME like '%{_escape_sql_like(params.field_name)}%'")
        if params.filter_string:
            conditions.append(params.filter_string)

        filter_str = " and ".join(conditions) if conditions else ""

        result = await _post("query", _query_payload(
            "BOS_ModifyLog",
            "FID,FCREATEDATE,FCREATORID,FOBJECTID,FFORMID,FOBJECTNO,FFIELDNAME,FOLDVALUE,FNEWVALUE",
            filter_str,
            params.order_string,
            params.start_row,
            params.limit
        ))
        rows = _rows(result)

        return _fmt({
            "form_id": "BOS_ModifyLog",
            "count": len(rows),
            "has_more": len(rows) == params.limit,
            "filter_summary": {
                "form_id": params.form_id or "全部",
                "bill_id": params.bill_id,
                "bill_no": params.bill_no,
                "user_name": params.user_name,
                "field_name": params.field_name,
                "date_range": f"{params.start_date or '~'} ~ {params.end_date or '至今'}",
            },
            "data": rows,
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_approval_flow",
    annotations={"title": "查询审批流程", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_approval_flow(params: ApprovalFlowInput) -> str:
    """查询金蝶云星空的审批流程记录。

    记录单据从提交到最终审核的完整审批轨迹，包括每个节点的审批人、时间、结果和意见。
    用于审批追溯、流程优化、合规检查。

    推荐场景：
    - 审批追溯：某张单据走过了哪些审批节点
    - 流程优化：分析审批时长和瓶颈
    - 合规检查：确认关键单据是否按流程审批

    注意：金蝶审批流程数据可能存储在多个表单中，
    如 V_SFA_ApprovalRecord（审批记录）、Workflow_Instance（流程实例）等。
    如查询无结果，请用 kingdee_get_fields 查看实际可用字段。

    Returns:
        str: JSON 格式的审批流程列表
    """
    try:
        conditions = []
        conditions.append(f"FFORMID = '{params.form_id}'")
        if params.bill_id:
            conditions.append(f"FOBJECTID = '{params.bill_id}'")
        if params.bill_no:
            conditions.append(f"FOBJECTNO like '%{_escape_sql_like(params.bill_no)}%'")
        if params.start_date:
            conditions.append(f"FCREATEDATE > '{params.start_date} 00:00:00'")
        if params.end_date:
            conditions.append(f"FCREATEDATE < '{params.end_date} 23:59:59'")
        if params.status and params.status != "all":
            status_map = {
                "pending": "审批中",
                "approved": "已通过",
                "rejected": "已驳回",
            }
            status_val = status_map.get(params.status, params.status)
            conditions.append(f"FRESULT like '%{status_val}%'")
        if params.filter_string:
            conditions.append(params.filter_string)

        filter_str = " and ".join(conditions) if conditions else ""

        result = await _post("query", _query_payload(
            "V_SFA_ApprovalRecord",
            "FID,FCREATEDATE,FCREATORID,FOBJECTID,FFORMID,FOBJECTNO,FNODEID,FNODENAME,FAPPROVERID,"
            "FAPPROVERNAME,FAPPROVEDATE,FRESULT,FOPINION,FREMARK",
            filter_str,
            params.order_string,
            params.start_row,
            params.limit
        ))
        rows = _rows(result)

        if not rows:
            result = await _post("query", _query_payload(
                "Workflow_Instance",
                "FID,FCREATEDATE,FUSERID,FFORMID,FObjectId,FObjectNo,FWorkflowId,FWorkflowName,"
                "FNodeId,FNodeName,FApproverId,FApproverName,FApproveDate,FResult,FOpinion",
                filter_str,
                params.order_string,
                params.start_row,
                params.limit
            ))
            rows = _rows(result)

        return _fmt({
            "form_id": "V_SFA_ApprovalRecord / Workflow_Instance",
            "count": len(rows),
            "has_more": len(rows) == params.limit,
            "filter_summary": {
                "form_id": params.form_id,
                "bill_id": params.bill_id,
                "bill_no": params.bill_no,
                "status": params.status,
                "date_range": f"{params.start_date or '~'} ~ {params.end_date or '至今'}",
            },
            "data": rows,
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_permission_changes",
    annotations={"title": "查询权限变更", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_permission_changes(params: PermissionChangeInput) -> str:
    """查询金蝶云星空的权限变更记录。

    记录用户权限的授予、撤销、修改操作。
    用于安全审计、合规检查、权限追溯。

    推荐场景：
    - 安全审计：谁在什么时候被授予/撤销了什么权限
    - 合规要求：保留权限变更的审计轨迹
    - 问题排查：某用户无法访问某功能的原因

    注意：金蝶权限数据可能存储在多个表单中，
    如 SEC_Permission（权限记录）、SEC_UserRole（用户角色关系）等。
    如查询无结果，请用 kingdee_get_fields 查看实际可用字段。

    Returns:
        str: JSON 格式的权限变更列表
    """
    try:
        conditions = []
        if params.user_name:
            conditions.append(f"FUSERNAME like '%{_escape_sql_like(params.user_name)}%'")
        if params.target_type:
            conditions.append(f"FTARGETTYPE like '%{_escape_sql_like(params.target_type)}%'")
        if params.object_type:
            conditions.append(f"FOBJECTTYPE like '%{_escape_sql_like(params.object_type)}%'")
        if params.object_name:
            conditions.append(f"FOBJECTNAME like '%{_escape_sql_like(params.object_name)}%'")
        if params.action:
            conditions.append(f"FACTION like '%{_escape_sql_like(params.action)}%'")
        if params.start_date:
            conditions.append(f"FCREATEDATE > '{params.start_date} 00:00:00'")
        if params.end_date:
            conditions.append(f"FCREATEDATE < '{params.end_date} 23:59:59'")
        if params.filter_string:
            conditions.append(params.filter_string)

        filter_str = " and ".join(conditions) if conditions else ""

        result = await _post("query", _query_payload(
            "SEC_Permission",
            "FID,FCREATEDATE,FCREATORID,FUSERNAME,FTARGETTYPE,FOBJECTTYPE,FOBJECTID,FOBJECTNAME,FACTION,FPRIVILEGE",
            filter_str,
            params.order_string,
            params.start_row,
            params.limit
        ))
        rows = _rows(result)

        if not rows:
            result = await _post("query", _query_payload(
                "SEC_UserRole",
                "FID,FCREATEDATE,FCREATORID,FUSERID,FUSERNAME,FROLEID,FROLENAME,FACTION",
                filter_str,
                params.order_string,
                params.start_row,
                params.limit
            ))
            rows = _rows(result)

        return _fmt({
            "form_id": "SEC_Permission / SEC_UserRole",
            "count": len(rows),
            "has_more": len(rows) == params.limit,
            "filter_summary": {
                "user_name": params.user_name,
                "target_type": params.target_type,
                "object_type": params.object_type,
                "object_name": params.object_name,
                "action": params.action,
                "date_range": f"{params.start_date or '~'} ~ {params.end_date or '至今'}",
            },
            "data": rows,
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_data_backup",
    annotations={"title": "查询数据备份记录", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_data_backup(params: DataBackupInput) -> str:
    """查询金蝶云星空的数据备份记录。

    记录系统的数据备份和恢复操作。
    用于灾备验证、合规检查、恢复演练。

    推荐场景：
    - 灾备验证：确认备份是否按计划执行
    - 合规要求：保留备份操作的审计轨迹
    - 恢复演练：查找可用的备份点

    注意：金蝶备份数据可能存储在系统配置表或其他后台表单中，
    如需访问请确认当前用户有系统管理权限。
    如查询无结果，请用 kingdee_get_fields 查看实际可用字段。

    Returns:
        str: JSON 格式的数据备份记录列表
    """
    try:
        conditions = []
        if params.backup_type:
            conditions.append(f"FBACKUPTYPE like '%{_escape_sql_like(params.backup_type)}%'")
        if params.status:
            conditions.append(f"FSTATUS like '%{_escape_sql_like(params.status)}%'")
        if params.operator:
            conditions.append(f"FOPERATOR like '%{_escape_sql_like(params.operator)}%'")
        if params.start_date:
            conditions.append(f"FBACKUPDATE > '{params.start_date} 00:00:00'")
        if params.end_date:
            conditions.append(f"FBACKUPDATE < '{params.end_date} 23:59:59'")
        if params.filter_string:
            conditions.append(params.filter_string)

        filter_str = " and ".join(conditions) if conditions else ""

        result = await _post("query", _query_payload(
            "DB_BackupRecord",
            "FID,FBACKUPDATE,FOPERATOR,FBACKUPTYPE,FSTATUS,FBACKUPFILE,FBACKUPSIZE,FREMARK",
            filter_str,
            params.order_string,
            params.start_row,
            params.limit
        ))
        rows = _rows(result)

        if not rows:
            result = await _post("query", _query_payload(
                "T_BAS_BackupRecord",
                "FID,FCREATEDATE,FCREATORID,FOPERATOR,FBACKUPTYPE,FSTATUS,FPATH,FSIZE",
                filter_str,
                params.order_string,
                params.start_row,
                params.limit
            ))
            rows = _rows(result)

        return _fmt({
            "form_id": "DB_BackupRecord / T_BAS_BackupRecord",
            "count": len(rows),
            "has_more": len(rows) == params.limit,
            "filter_summary": {
                "backup_type": params.backup_type or "全部",
                "status": params.status or "全部",
                "operator": params.operator,
                "date_range": f"{params.start_date or '~'} ~ {params.end_date or '至今'}",
            },
            "data": rows,
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_purchase_inquiry",
    annotations={"title": "查询采购询价单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_purchase_inquiry(params: QueryInput) -> str:
    """查洵采购询价单（SVM_InquiryBill/RFQ）列表。

    采购询价单（Request for Quotation）用于向供应商询价，收集报价信息。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定供应商: "FSupplierId.FNumber='S001'"

    推荐 field_keys：
    FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FMaterialId.FName,FPrice

    Returns:
        str: JSON 格式的询价单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName"
        result = await _post("query", _query_payload(
            "SVM_InquiryBill", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_supplier_quotes",
    annotations={"title": "查询供应商报价单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_supplier_quotes(params: QueryInput) -> str:
    """查洵供应商报价单（SVM_QuoteBill）列表。

    供应商报价单是供应商对询价单的响应，包含物料价格信息。
    可用于比价分析，选择最优供应商。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定供应商: "FSupplierId.FNumber='S001'"
    - 指定物料: "FMaterialId.FNumber='MAT001'"

    推荐 field_keys：
    FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FMaterialId.FName,FPrice,FQuantity

    Returns:
        str: JSON 格式的报价单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FID,FBillNo,FDate,FDocumentStatus,FSupplierId.FName,FMaterialId.FName,FPrice"
        result = await _post("query", _query_payload(
            "SVM_QuoteBill", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)




# ─────────────────────────────────────────────
# 杂项出入库和调拨工具
# ─────────────────────────────────────────────

@mcp.tool(
    name="kingdee_query_misc_movement_detail",
    annotations={"title": "查询杂项出入库明细表", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_misc_movement_detail(params: QueryInput) -> str:
    """查询杂项出入库明细表（STK_MiscMovementDetail）。

    用于查看杂项出入库的明细数据，包括其他入库、其他出库等。

    常用 filter_string：
    - 指定日期范围: "FBillDate>='2024-01-01' and FBillDate<='2024-12-31'"
    - 指定物料: "FMaterialId.FNumber='MAT001'"
    - 指定仓库: "FStockId.FNumber='WH01'"

    推荐 field_keys（默认已包含关键字段）：
    FID,FBillNo,FBillDate,FDocumentStatus,FStockOrgId.FName,
    FMaterialId.FNumber,FMaterialId.FName,FUnitId.FName,FQty,FPrice,FAmount

    Returns:
        str: JSON 格式的杂项出入库明细列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else (
                "FID,FBillNo,FBillDate,FDocumentStatus,FStockOrgId.FName,"
                "FMaterialId.FNumber,FMaterialId.FName,FUnitId.FName,"
                "FQty,FPrice,FAmount"
            )
        result = await _post("query", _query_payload(
            "STK_MiscMovementDetail", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({
            "form_id": "STK_MiscMovementDetail",
            "count": len(rows),
            "has_more": len(rows) == params.limit,
            "data": rows
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_transfer_pending_detail",
    annotations={"title": "查询分步式调出未调入明细", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_transfer_pending_detail(params: QueryInput) -> str:
    """查询分步式调出未调入明细表（STK_TransferPendingDetail）。

    用于查看分步式调拨流程中，已调出但未调入的单据明细。

    常用 filter_string：
    - 指定调出日期范围: "FOutDate>='2024-01-01' and FOutDate<='2024-12-31'"
    - 指定物料: "FMaterialId.FNumber='MAT001'"
    - 指定调出仓库: "FOutStockId.FNumber='WH01'"

    推荐 field_keys（默认已包含关键字段）：
    FID,FBillNo,FOutDate,FInDate,FDocumentStatus,FStockOrgId.FName,
    FOutStockId.FName,FInStockId.FName,FMaterialId.FNumber,FMaterialId.FName,
    FUnitId.FName,FOutQty,FInQty,FPendingQty

    Returns:
        str: JSON 格式的分步式调出未调入明细列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else (
                "FID,FBillNo,FOutDate,FInDate,FDocumentStatus,FStockOrgId.FName,"
                "FOutStockId.FName,FInStockId.FName,FMaterialId.FNumber,FMaterialId.FName,"
                "FUnitId.FName,FOutQty,FInQty,FPendingQty"
            )
        result = await _post("query", _query_payload(
            "STK_TransferPendingDetail", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({
            "form_id": "STK_TransferPendingDetail",
            "count": len(rows),
            "has_more": len(rows) == params.limit,
            "data": rows
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_transfer_apply",
    annotations={"title": "查询调拨申请单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_transfer_apply(params: QueryInput) -> str:
    """查询调拨申请单（STK_TransferApply）列表。

    调拨申请单是调拨业务的起点，可下推生成直接调拨单或分步式调拨单。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定日期范围: "FBillDate>='2024-01-01' and FBillDate<='2024-12-31'"
    - 指定调出仓库: "FOutStockId.FNumber='WH01'"
    - 指定调入仓库: "FInStockId.FNumber='WH02'"
    - 未关闭: "FCloseStatus='A' and FBusinessClose='A'"

    推荐 field_keys（默认已包含关键字段）：
    FID,FBillNo,FBillDate,FDocumentStatus,FStockOrgId.FName,
    FOutStockId.FName,FInStockId.FName,FTransferType,
    FMaterialId.FNumber,FMaterialId.FName,FUnitId.FName,FQty,FPrice,FAmount

    Returns:
        str: JSON 格式的调拨申请单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else (
                "FID,FBillNo,FBillDate,FDocumentStatus,FStockOrgId.FName,"
                "FOutStockId.FName,FInStockId.FName,FTransferType,"
                "FMaterialId.FNumber,FMaterialId.FName,FUnitId.FName,FQty,FPrice,FAmount"
            )
        result = await _post("query", _query_payload(
            "STK_TransferApply", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({
            "form_id": "STK_TransferApply",
            "count": len(rows),
            "has_more": len(rows) == params.limit,
            "data": rows
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_transfer_direct",
    annotations={"title": "查询直接调拨单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_transfer_direct(params: QueryInput) -> str:
    """查询直接调拨单（STK_TransferDirect）列表。

    直接调拨单用于一步完成调拨业务，同时更新调出仓和调入仓库存。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定日期范围: "FBillDate>='2024-01-01' and FBillDate<='2024-12-31'"
    - 指定调出仓库: "FOutStockId.FNumber='WH01'"
    - 指定调入仓库: "FInStockId.FNumber='WH02'"
    - 未关闭: "FCloseStatus='A' and FBusinessClose='A'"

    推荐 field_keys（默认已包含关键字段）：
    FID,FBillNo,FBillDate,FDocumentStatus,FStockOrgId.FName,
    FOutStockId.FName,FInStockId.FName,FMaterialId.FNumber,
    FMaterialId.FName,FUnitId.FName,FQty,FPrice,FAmount

    Returns:
        str: JSON 格式的直接调拨单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else (
                "FID,FBillNo,FBillDate,FDocumentStatus,FStockOrgId.FName,"
                "FOutStockId.FName,FInStockId.FName,FMaterialId.FNumber,"
                "FMaterialId.FName,FUnitId.FName,FQty,FPrice,FAmount"
            )
        result = await _post("query", _query_payload(
            "STK_TransferDirect", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({
            "form_id": "STK_TransferDirect",
            "count": len(rows),
            "has_more": len(rows) == params.limit,
            "data": rows
        })
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_push_stock_transfer",
    annotations={"title": "调拨申请下推调拨单", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_push_stock_transfer(params: PushDownInput) -> str:
    """从调拨申请单下推到直接调拨单（STK_TransferApply -> STK_TransferDirect）。

    用于将调拨申请单下推生成直接调拨单，一步完成调拨。

    参数说明：
    - form_id: 固定为 STK_TransferApply（调拨申请单）
    - target_form_id: 固定为 STK_TransferDirect（直接调拨单）
    - source_bill_nos: 调拨申请单的单据编号列表

    转换规则说明：
    - 默认（rule_id=空）：使用系统配置的默认转换规则
    - enable_default_rule=true：强制启用默认下推规则
    - rule_id 显式指定：绕过默认规则，使用指定规则

    响应包含：
    - Result.ResponseStatus：保存结果（IsSuccess 判断整体是否成功）
    - Result.ConvertResponseStatus：每行下推转换结果

    Returns:
        str: JSON，含 success / bill_nos / next_action 字段
    """
    try:
        push_data: dict[str, Any] = {
            "TargetFormId": "STK_TransferDirect",
            "Numbers": params.source_bill_nos,
        }
        if params.rule_id:
            push_data["RuleId"] = params.rule_id
        if params.enable_default_rule:
            push_data["IsEnableDefaultRule"] = "true"
        if params.draft_on_fail:
            push_data["IsDraftWhenSaveFail"] = "true"
        result = await _post_raw("push", "STK_TransferApply", push_data)
        status_data = _result_status(result, "push")
        rs = result.get("Result", result) if isinstance(result, dict) else {}
        numbers = rs.get("Numbers", [])
        ids = rs.get("Ids", [])
        if status_data.get("success"):
            status_data["source_bill_nos"] = params.source_bill_nos
            status_data["target_form_id"] = "STK_TransferDirect"
            if numbers:
                status_data["target_bill_nos"] = numbers
            if ids:
                status_data["target_fids"] = ids if isinstance(ids, list) else [ids]
            status_data["tip"] = (
                f"已生成 {len(numbers)} 张直接调拨单，"
                "请依次调用 kingdee_submit_bills + kingdee_audit_bills 完成提交和审核"
            )
        return _fmt(status_data)
    except Exception as e:
        return _err(e, op="push")


# ─────────────────────────────────────────────
# Prompts（内置提示词模板）
# ─────────────────────────────────────────────

@mcp.prompt(name="查询采购订单")
def prompt_query_purchase_orders() -> list[UserMessage]:
    """查询已审核采购订单的提示词模板"""
    return [
        UserMessage(
            content="请帮我查询最近20条已审核的采购订单，"
                    "包含单据号、日期、供应商名称和金额，按日期倒序排列。"
        )
    ]


@mcp.prompt(name="查询即时库存")
def prompt_query_inventory() -> list[UserMessage]:
    """查询当前库存的提示词模板"""
    return [
        UserMessage(
            content="请查询当前所有有库存（数量大于0）的物料，"
                    "列出物料编码、名称、仓库和数量。"
        )
    ]


@mcp.prompt(name="新建采购订单")
def prompt_create_purchase_order() -> list[UserMessage]:
    """新建采购订单的提示词模板"""
    return [
        UserMessage(
            content="请帮我新建一张采购订单。需要提供以下信息：\n"
                    "1. 供应商编码（如 S001）\n"
                    "2. 物料编码（如 MAT001）\n"
                    "3. 数量\n"
                    "4. 单价\n"
                    "5. 采购部门编码（如 D001）\n"
                    "请告诉我以上信息，我来帮你创建。"
        )
    ]


# ─────────────────────────────────────────────
# Resources（上下文资源）
# ─────────────────────────────────────────────

@mcp.resource("kingdee://forms", mime_type="application/json")
def resource_form_catalog() -> str:
    """金蝶常用表单目录，包含 form_id、中文名称、描述和推荐查询字段"""
    return json.dumps(
        [{
            "form_id": k,
            "name": v["name"],
            "alias": v["alias"],
            "desc": v.get("desc", ""),
            "recommended_fields": v["fields"],
            "db_tables": v.get("db_tables", ()),
            "has_business_rules": bool(v.get("business_rules")),
        } for k, v in FORM_CATALOG.items()],
        ensure_ascii=False, indent=2
    )


@mcp.resource("kingdee://help", mime_type="text/plain; charset=utf-8")
def resource_help() -> str:
    """金蝶 MCP Server 使用指南"""
    return """金蝶 MCP Server 使用指南
====================

## 供应链（SCM）查询
- kingdee_query_purchase_orders          查询采购订单列表（默认含关联数量/累计入库）
- kingdee_query_purchase_order_progress 查询采购订单执行进度（表体分录级）
- kingdee_query_purchase_requisitions    查询采购申请单
- kingdee_query_purchase_inquiry         查询采购询价单（RFQ）
- kingdee_query_supplier_quotes          查询供应商报价单
- kingdee_query_sale_orders              查询销售订单
- kingdee_query_sale_quotations          查询销售报价单
- kingdee_query_stock_bills              查询出入库单
- kingdee_query_stock_transfer_apply     查询调拨申请单
- kingdee_query_inventory                查询即时库存
- kingdee_query_quality_inspections     查询来料检验单（IQC）

## 基础资料查询
- kingdee_query_materials    查询物料档案
- kingdee_query_partners     查询客户/供应商

## 通用查询
- kingdee_query_bills        通用单据查询（任意 form_id）

## 写操作（会修改 ERP 数据）
- kingdee_save_bill      新建或修改单据
- kingdee_submit_bills   提交单据
- kingdee_audit_bills    审核单据
- kingdee_unaudit_bills  反审核单据
- kingdee_delete_bills   删除单据
- kingdee_push_bill      下推单据（采购订单→收料通知单/入库单；销售订单→出库单）

## 采购订单核心业务规则
- 关联数量 = 累计收料数量 + 累计入库数量
- 关联数量 >= 订单数量 → 无法下推收料单/入库单
- 勾选控制交货数量 → 关联数量 >= 交货下限无法下推，超交货上限无法保存
- 累计入库数量 >= 交货下限 → 该行自动业务关闭
- 冻结/终止的分录行不允许编辑和关联操作
- 采购订单被付款单关联后，不可反审核

## 销售订单核心业务规则
- 累计出库数量 >= 订单数量 → 该行自动业务关闭
- 冻结/终止的分录行不允许编辑和关联操作

## 采购入库单核心业务规则
- 入库单审核时累加采购订单【累计入库数量】；反审核时扣减
- 勾选控制交货数量时，入库数量不能超过采购订单【交货上限】

## 来料检验核心业务规则
- 物料勾选来料检验时，必须先收料检验合格后再入库
- 合格物料下推入库单至合格品仓库；不合格物料走特采或退货流程

## 单据状态枚举
- A=创建 B=审核中 C=已审核 D=重新审核 Z=暂存
- 业务状态 A=正常 B=业务关闭/冻结/终止

## 元数据
- kingdee_list_forms   搜索可用表单（不知道 form_id 时先用这个）
- kingdee_get_fields  获取表单字段列表及业务规则

## SQL 数据库探查
- kingdee_discover_tables            搜索表名
- kingdee_discover_columns            搜索列名
- kingdee_describe_table              查看表结构
- kingdee_discover_metadata_candidates 查看 form_id 对应的数据库表

## 常用 filter_string 示例
- 已审核: FDocumentStatus='C'
- 指定日期: FDate>='2024-01-01' and FDate<='2024-12-31'
- 模糊搜索: FName like '%关键词%'
- 未关闭: FCloseStatus='A'
- 业务正常: FBusinessClose='A'

## 成本管理（需启用成本模块）
- kingdee_query_material_cost              查询物料成本库
- kingdee_query_cost_calculation         查询成本计算单
- kingdee_query_cost_centers             查询成本中心
- kingdee_query_cost_items              查询成本项目
- kingdee_query_product_standard_cost    查询产品标准成本
"""


# ─────────────────────────────────────────────
# 成本管理工具（存货核算、产品成本、标准成本）
# ─────────────────────────────────────────────

class MaterialCostQueryInput(QueryInput):
    """物料成本库查询输入模型"""
    pass


@mcp.tool(
    name="kingdee_query_material_cost",
    annotations={"title": "查询物料成本库", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_material_cost(params: QueryInput) -> str:
    """查询物料成本库（BD_MaterialCost）。

    返回物料的标准成本、最新成本、平均成本等信息。

    常用 filter_string：
    - 指定物料: "FMaterialId.FNumber='MAT001'"
    - 指定成本组织: "FCostOrgId.FNumber='100'"

    推荐 field_keys：
    FMaterialId.FNumber,FMaterialId.FName,FUnitId.FName,FStdCost,FLatestCost,FAvgCost

    Returns:
        str: JSON 格式的物料成本列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FMaterialId.FNumber,FMaterialId.FName,FUnitId.FName,FStdCost,FLatestCost,FAvgCost"
        result = await _post("query", _query_payload(
            "BD_MaterialCost", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_material_target_cost",
    annotations={"title": "查询物料目标成本单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_material_target_cost(params: QueryInput) -> str:
    """查询物料目标成本单（BD_MatTargetCost）。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定物料: "FMaterialId.FNumber='MAT001'"

    推荐 field_keys：
    FBillNo,FDate,FDocumentStatus,FMaterialId.FNumber,FMaterialId.FName,FTargetCost

    Returns:
        str: JSON 格式的目标成本单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FBillNo,FDate,FDocumentStatus,FMaterialId.FNumber,FMaterialId.FName,FTargetCost"
        result = await _post("query", _query_payload(
            "BD_MatTargetCost", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_cost_calculation",
    annotations={"title": "查询成本计算单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_cost_calculation(params: QueryInput) -> str:
    """查询成本计算单（CB_CostCalBill）列表。

    常用 filter_string：
    - 指定年度: "FYear=2024"
    - 指定期间: "FPeriod='01'"
    - 指定物料: "FMaterialId.FNumber='MAT001'"

    推荐 field_keys：
    FYear,FPeriod,FMaterialId.FNumber,FMaterialId.FName,FCostAmt,FMaterialCost,FLabourCost

    Returns:
        str: JSON 格式的成本计算单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FYear,FPeriod,FMaterialId.FNumber,FMaterialId.FName,FCostAmt,FMaterialCost,FLabourCost"
        result = await _post("query", _query_payload(
            "CB_CostCalBill", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_cost_centers",
    annotations={"title": "查询成本中心", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_cost_centers(params: QueryInput) -> str:
    """查询成本中心基础资料（CB_CostCenter）。

    常用 filter_string：
    - 指定编码: "FNumber like 'CC%'"
    - 启用状态: "FIsActive='1'"

    推荐 field_keys：
    FNumber,FName,FDeptId.FName,FIsActive

    Returns:
        str: JSON 格式的成本中心列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FNumber,FName,FDeptId.FName,FIsActive"
        result = await _post("query", _query_payload(
            "CB_CostCenter", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_cost_items",
    annotations={"title": "查询成本项目", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_cost_items(params: QueryInput) -> str:
    """查询成本项目基础资料（CB_CostItem）。

    常用 filter_string：
    - 指定编码: "FNumber like 'CI%'"
    - 成本项目类型: "FCostItemType='1'"

    推荐 field_keys：
    FNumber,FName,FCostItemType,FIsActive

    Returns:
        str: JSON 格式的成本项目列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FNumber,FName,FCostItemType,FIsActive"
        result = await _post("query", _query_payload(
            "CB_CostItem", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_product_standard_cost",
    annotations={"title": "查询产品标准成本", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_product_standard_cost(params: QueryInput) -> str:
    """查询产品标准成本（STD_ProductCostQuery）。

    常用 filter_string：
    - 指定物料: "FMaterialId.FNumber='MAT001'"
    - 指定成本版本: "FCostVersionId.FNumber='STD01'"

    推荐 field_keys：
    FMaterialId.FNumber,FMaterialId.FName,FUnitId.FName,FStdCost,FMaterialCost,FLabourCost,FFeeCost

    Returns:
        str: JSON 格式的产品标准成本列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FMaterialId.FNumber,FMaterialId.FName,FUnitId.FName,FStdCost,FMaterialCost,FLabourCost,FFeeCost"
        result = await _post("query", _query_payload(
            "STD_ProductCostQuery", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_cost_adjustments",
    annotations={"title": "查询成本调整单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_cost_adjustments(params: QueryInput) -> str:
    """查询成本调整单（STK_CostAdjust）。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定调整类型: "FAdjustType='1'"

    推荐 field_keys：
    FBillNo,FDate,FDocumentStatus,FCostOrgId.FNumber,FCostOrgId.FName,FAdjustType,FAdjustAmount

    Returns:
        str: JSON 格式的成本调整单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FBillNo,FDate,FDocumentStatus,FCostOrgId.FNumber,FCostOrgId.FName,FAdjustType,FAdjustAmount"
        result = await _post("query", _query_payload(
            "STK_CostAdjust", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_save_cost_adjustment",
    annotations={"title": "保存成本调整单", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_save_cost_adjustment(params: SaveInput) -> str:
    """新建或修改成本调整单（STK_CostAdjust）。

    model 示例：
    {
      "FDate": "2024-01-15",
      "FCostOrgId": {"FNumber": "100"},
      "FAdjustType": "1",
      "FCostAdjustEntry": [
        {"FMaterialId": {"FNumber": "MAT001"}, "FAdjustQty": 100, "FAdjustPrice": 10.5}
      ]
    }

    Returns:
        str: JSON，含 FID 和 FBillNo
    """
    try:
        model = dict(params.model)
        model.setdefault("FID", 0)
        result = await _post_raw(
            "save", "STK_CostAdjust", model,
            need_return_fields=["FID", "FBillNo"],
        )
        status_data = _result_status(result, "save")
        if status_data.get("success"):
            status_data["tip"] = "成本调整单已保存，需要提交+审核后才能生效"
        return _fmt(status_data)
    except Exception as e:
        return _err(e, op="save")


@mcp.tool(
    name="kingdee_query_instant_cost_compare",
    annotations={"title": "即时成本对比分析", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_instant_cost_compare(params: QueryInput) -> str:
    """查询即时成本对比分析表（STK_InstantCostCompare）。

    对比即时成本与核算成本的差异。

    常用 filter_string：
    - 指定物料: "FMaterialId.FNumber='MAT001'"
    - 指定仓库: "FStockId.FNumber='WH01'"

    推荐 field_keys：
    FMaterialId.FNumber,FMaterialId.FName,FStockId.FName,FInstantCost,F核算成本,FDiffAmt

    Returns:
        str: JSON 格式的即时成本对比列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FMaterialId.FNumber,FMaterialId.FName,FStockId.FName,FInstantCost,FCostPrice,FDiffAmt"
        result = await _post("query", _query_payload(
            "STK_InstantCostCompare", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_cost_trend",
    annotations={"title": "成本价趋势分析", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_cost_trend(params: QueryInput) -> str:
    """查询成本价趋势分析表（STK_CostTrend）。

    分析物料成本价格的变化趋势。

    常用 filter_string：
    - 指定物料: "FMaterialId.FNumber='MAT001'"
    - 指定日期范围: "FDate>='2024-01-01' and FDate<='2024-12-31'"

    推荐 field_keys：
    FMaterialId.FNumber,FMaterialId.FName,FDate,FCostPrice,FPriceChange

    Returns:
        str: JSON 格式的成本价趋势列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FMaterialId.FNumber,FMaterialId.FName,FDate,FCostPrice,FPriceChange"
        result = await _post("query", _query_payload(
            "STK_CostTrend", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_finished_product_cost",
    annotations={"title": "完工入库成本查询", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_finished_product_cost(params: QueryInput) -> str:
    """查询完工入库产品成本（CB_FinishInCostQuery）。

    常用 filter_string：
    - 指定生产订单: "FMoBillNo='MO000001'"
    - 指定期间: "FYear=2024 and FPeriod='01'"

    推荐 field_keys：
    FMoBillNo,FMaterialId.FNumber,FMaterialId.FName,FFinishQty,FCostPrice,FCostAmt

    Returns:
        str: JSON 格式的完工成本列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FMoBillNo,FMaterialId.FNumber,FMaterialId.FName,FFinishQty,FCostPrice,FCostAmt"
        result = await _post("query", _query_payload(
            "CB_FinishInCostQuery", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_material_cost_usage",
    annotations={"title": "材料耗用成本查询", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_material_cost_usage(params: QueryInput) -> str:
    """查询生产材料耗用成本（CB_MaterialCostQuery）。

    常用 filter_string：
    - 指定生产订单: "FMoBillNo='MO000001'"
    - 指定物料: "FMaterialId.FNumber='MAT001'"

    推荐 field_keys：
    FMoBillNo,FMaterialId.FNumber,FMaterialId.FName,FConsumeQty,FCostPrice,FCostAmt

    Returns:
        str: JSON 格式的材料耗用成本列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FMoBillNo,FMaterialId.FNumber,FMaterialId.FName,FConsumeQty,FCostPrice,FCostAmt"
        result = await _post("query", _query_payload(
            "CB_MaterialCostQuery", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


# ─────────────────────────────────────────────
# 生产管理工具（生产订单/领料单/入库单）
# ─────────────────────────────────────────────

class ProductionOrderBillIdsInput(BillIdsInput):
    """生产订单单据ID输入模型"""
    pass


@mcp.tool(
    name="kingdee_query_production_orders",
    annotations={"title": "查询生产订单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_production_orders(params: QueryInput) -> str:
    """查询生产订单（PRD_MO）列表。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定日期: "FDate>='2024-01-01'"
    - 进行中: "FStatus='2'"  (1=计划,2=确认,3=投料,4=汇报,5=入库)
    - 指定物料: "FMaterialId.FNumber='MAT001'"

    推荐 field_keys：
    FID,FBillNo,FDate,FDocumentStatus,FMaterialId.FName,FQty,FPlanStartDate,FPlanFinishDate,FStatus

    Returns:
        str: JSON 格式的生产订单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FID,FBillNo,FDate,FDocumentStatus,FMaterialId.FNumber,FMaterialId.FName,FQty,FPlanStartDate,FPlanFinishDate,FStatus"
        result = await _post("query", _query_payload(
            "PRD_MO", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_production_pick_materials",
    annotations={"title": "查询生产领料单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_production_pick_materials(params: QueryInput) -> str:
    """查询生产领料单（PRD_PickMtrl）列表。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定生产订单: "FMoBillNo='MO000001'"
    - 指定仓库: "FStockId.FNumber='CK001'"

    推荐 field_keys：
    FID,FBillNo,FDate,FDocumentStatus,FMoBillNo,FMaterialId.FName,FPickQty,FStockId.FName

    Returns:
        str: JSON 格式的生产领料单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FID,FBillNo,FDate,FDocumentStatus,FMoBillNo,FMaterialId.FNumber,FMaterialId.FName,FPickQty,FStockId.FName"
        result = await _post("query", _query_payload(
            "PRD_PickMtrl", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_query_production_stock_in",
    annotations={"title": "查询生产入库单", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_production_stock_in(params: QueryInput) -> str:
    """查询生产入库单（PRD_Instock）列表。

    常用 filter_string：
    - 已审核: "FDocumentStatus='C'"
    - 指定生产订单: "FMoBillNo='MO000001'"
    - 指定仓库: "FStockId.FNumber='CK001'"

    推荐 field_keys：
    FID,FBillNo,FDate,FDocumentStatus,FMoBillNo,FMaterialId.FName,FInQty,FStockId.FName

    Returns:
        str: JSON 格式的生产入库单列表
    """
    try:
        fk = params.field_keys if params.field_keys != "FID,FBillNo,FDate,FDocumentStatus" \
            else "FID,FBillNo,FDate,FDocumentStatus,FMoBillNo,FMaterialId.FNumber,FMaterialId.FName,FInQty,FStockId.FName"
        result = await _post("query", _query_payload(
            "PRD_Instock", fk, params.filter_string,
            params.order_string, params.start_row, params.limit
        ))
        rows = _rows(result)
        return _fmt({"count": len(rows), "has_more": len(rows) == params.limit, "data": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_view_production_order",
    annotations={"title": "查看生产订单详情", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_view_production_order(params: ViewInput) -> str:
    """查看生产订单（PRD_MO）完整详情。

    必填参数：
    - form_id: "PRD_MO"
    - bill_id: 单据 FID 或 bill_no: 单据编号

    Returns:
        str: JSON 格式的生产订单完整数据
    """
    try:
        result = await _post("view", ["PRD_MO", params.to_view_payload()])
        return _fmt({"form_id": "PRD_MO", "data": result.get("Result", result)})
    except Exception as e:
        return _err(e)


class ProductionOrderSaveInput(SaveInput):
    """生产订单保存输入模型"""
    pass


@mcp.tool(
    name="kingdee_save_production_order",
    annotations={"title": "新建或修改生产订单", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_save_production_order(params: ProductionOrderSaveInput) -> str:
    """新建或修改生产订单（PRD_MO）。

    新建示例：
    {
      "FDate": "2024-01-15",
      "FMaterialId": {"FNumber": "MAT001"},
      "FQty": 100,
      "FPlanStartDate": "2024-01-20",
      "FPlanFinishDate": "2024-01-25"
    }

    Returns:
        str: JSON，含 FID 和 FBillNo
    """
    try:
        model = dict(params.model)
        model.setdefault("FID", 0)

        # 自动修正字段名（与 kingdee_save_bill 同口径）：生产订单同样支持元数据纠错
        auto_fixes = []
        unknown_fields = []
        validator = await _get_metadata_validator("PRD_MO")
        if validator:
            model, auto_fixes, unknown_fields = validator.validate_and_fix(model)

        result = await _post_raw(
            "save", "PRD_MO", model,
            need_return_fields=["FID", "FBillNo"],
        )
        status_data = _result_status(result, "save")
        if status_data.get("success"):
            status_data["tip"] = "生产订单已保存为草稿，需要提交+审核后才能下推领料单"
            if auto_fixes:
                status_data["auto_fixes"] = auto_fixes
                status_data["tip"] += f"（自动修正了 {len(auto_fixes)} 处字段名，详见 auto_fixes）"
            if unknown_fields:
                status_data["unknown_fields"] = unknown_fields
                status_data["tip"] += (
                    f"（另有 {len(unknown_fields)} 个字段无法识别、金蝶可能不认，"
                    f"详见 unknown_fields）"
                )
        else:
            if auto_fixes:
                status_data["auto_fixes"] = auto_fixes
            if unknown_fields:
                status_data["unknown_fields"] = unknown_fields
                status_data["field_hint"] = (
                    "部分字段无法识别（见 unknown_fields），"
                    "请用 kingdee_get_fields 查生产订单的真实字段名后重试"
                )
        return _fmt(status_data)
    except Exception as e:
        return _err(e, op="save")


@mcp.tool(
    name="kingdee_submit_production_orders",
    annotations={"title": "提交生产订单", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_submit_production_orders(params: ProductionOrderBillIdsInput) -> str:
    """提交生产订单（PRD_MO）至审核队列。

    Returns:
        str: JSON，含 success / next_action / bill_ids
    """
    try:
        result = await _post_raw("submit", "PRD_MO", {"Ids": params.bill_ids})
        status_data = _result_status(result, "submit", requested_ids=params.bill_ids)
        if status_data.get("success"):
            status_data["next_action"] = "kingdee_audit_production_orders"
        return _fmt(status_data)
    except Exception as e:
        return _err(e, op="submit")


@mcp.tool(
    name="kingdee_audit_production_orders",
    annotations={"title": "审核生产订单", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_audit_production_orders(params: ProductionOrderBillIdsInput) -> str:
    """审核生产订单（PRD_MO）。

    Returns:
        str: JSON，含 success / bill_ids
    """
    try:
        result = await _post_raw("audit", "PRD_MO", {"Ids": params.bill_ids})
        return _fmt(_result_status(result, "audit", requested_ids=params.bill_ids))
    except Exception as e:
        return _err(e, op="audit")


class ProductionPickPushInput(BaseModel):
    """生产订单下推领料单输入"""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    bill_nos: List[str] = Field(description="源单生产订单编号列表")
    rule_id: Optional[str] = Field(default=None, description="转换规则ID")
    draft_on_fail: bool = Field(default=True)


@mcp.tool(
    name="kingdee_push_production_pick",
    annotations={"title": "生产订单下推领料单", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_push_production_pick(params: ProductionPickPushInput) -> str:
    """从生产订单下推生成生产领料单（PRD_PickMtrl）。

    Returns:
        str: JSON，含 success / target_bill_nos / next_action
    """
    try:
        push_data: dict[str, Any] = {"TargetFormId": "PRD_PickMtrl", "Numbers": params.bill_nos}
        if params.rule_id:
            push_data["RuleId"] = params.rule_id
        if params.draft_on_fail:
            push_data["IsDraftWhenSaveFail"] = "true"
        result = await _post_raw("push", "PRD_MO", push_data)
        status_data = _result_status(result, "push")
        if status_data.get("success"):
            status_data["next_action"] = "kingdee_submit_bills + kingdee_audit_bills"
            status_data["tip"] = "领料单审核时扣减即时库存"
        return _fmt(status_data)
    except Exception as e:
        return _err(e, op="push")


class ProductionStockInPushInput(BaseModel):
    """生产领料单下推入库输入"""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    bill_nos: List[str] = Field(description="源单生产领料单编号列表")
    rule_id: Optional[str] = Field(default=None)
    draft_on_fail: bool = Field(default=True)


@mcp.tool(
    name="kingdee_push_production_stock_in",
    annotations={"title": "生产领料单下推入库单", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_push_production_stock_in(params: ProductionStockInPushInput) -> str:
    """从生产领料单下推生成生产入库单（PRD_Instock）。

    Returns:
        str: JSON，含 success / target_bill_nos / next_action
    """
    try:
        push_data: dict[str, Any] = {"TargetFormId": "PRD_Instock", "Numbers": params.bill_nos}
        if params.rule_id:
            push_data["RuleId"] = params.rule_id
        if params.draft_on_fail:
            push_data["IsDraftWhenSaveFail"] = "true"
        result = await _post_raw("push", "PRD_PickMtrl", push_data)
        status_data = _result_status(result, "push")
        if status_data.get("success"):
            status_data["next_action"] = "kingdee_submit_bills + kingdee_audit_bills"
            status_data["tip"] = "入库单审核时增加即时库存"
        return _fmt(status_data)
    except Exception as e:
        return _err(e, op="push")


# ─────────────────────────────────────────────
# 计划管理 + 生产汇报
# ─────────────────────────────────────────────

class MRPResultQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(default="", description="过滤条件，如 FMaterialId.FNumber='123'")
    top: int = Field(default=200, description="返回条数限制")
    orderby: str = Field(default="FCreateDate DESC", description="排序字段")


@mcp.tool(
    name="kingdee_query_mrp_result",
    annotations={"title": "MRP运算结果查询", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_query_mrp_result(params: MRPResultQueryInput) -> str:
    """查询 MRP 运算结果（PLAN_MRPResult）。

    来自销售订单/销售预测/库存不足等需求，经 MRP 运算生成的计划订单建议。
    可下推生成采购申请/生产订单。

    Returns:
        str: JSON 数组，每条含 FBillNo/FMaterialId/FSrcBillNo/FPurchaseQty 等字段。
    """
    try:
        payload = _query_payload("PLAN_MRPResult", "FDetailId,FPlanQty,FBillNo,FMaterialId,FUnitId,FPlanDate,FMoBillNo,FPOBillNo,FPRBillNo,FSourceBillType,FSrcBillNo,FSupplyOrgId,FRequireOrgId,FSupplyDate,FDocumentStatus", params.filter_string, params.orderby, 0, params.top)
        result = await _post("query", payload)
        return _fmt(result)
    except Exception as e:
        return _err(e, op="query")


class ProductionPlanQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(default="", description="过滤条件")
    top: int = Field(default=200, description="返回条数限制")
    orderby: str = Field(default="FCreateDate DESC", description="排序字段")


@mcp.tool(
    name="kingdee_query_production_plan",
    annotations={"title": "生产计划单查询", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_query_production_plan(params: ProductionPlanQueryInput) -> str:
    """查询生产计划单（PLAN_ProductionPlan）。

    生产计划单是 MRP 运算后手工调整的计划单据，可直接下推生成生产订单。

    Returns:
        str: JSON 数组。
    """
    try:
        payload = _query_payload("PLAN_ProductionPlan", "FBillNo,FMaterialId,FMaterialName,FPlanQty,FPlanStartDate,FPlanEndDate,FStatus,FWorkShopId,FDocumentStatus", params.filter_string, params.orderby, 0, params.top)
        result = await _post("query", payload)
        return _fmt(result)
    except Exception as e:
        return _err(e, op="query")


class ProductionReportQueryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    filter_string: str = Field(default="", description="过滤条件，如 FMaterialId.FNumber='123'")
    top: int = Field(default=200, description="返回条数限制")
    orderby: str = Field(default="FCreateDate DESC", description="排序字段")


@mcp.tool(
    name="kingdee_query_production_report",
    annotations={"title": "生产汇报单查询", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": False}
)
async def kingdee_query_production_report(params: ProductionReportQueryInput) -> str:
    """查询生产汇报单（PRD_MOReport）。

    生产汇报记录工序完成数量/工时/良品率等信息，是生产入库的提前工序。

    Returns:
        str: JSON 数组，含 FBillNo/FMOId/FMaterialId/FReportQty/FHourQty 等。
    """
    try:
        payload = _query_payload("PRD_MOReport", "FBillNo,FMOId,FMOBillNo,FMaterialId,FMaterialName,FReportQty,FUnitId,FFinishedQty,FScrapQty,FHourQty,FWorkStationId,FWorkGroupId,FProcessId,FDocumentStatus,FCreateDate", params.filter_string, params.orderby, 0, params.top)
        result = await _post("query", payload)
        return _fmt(result)
    except Exception as e:
        return _err(e, op="query")


# ─────────────────────────────────────────────
# 财务报表查询（GetSysReportData，专用 KDSReportAPIService 端点）
# ─────────────────────────────────────────────

class ReportQueryInput(BaseModel):
    """财务报表查询入参：form_id 为报表标识，data 为透传给 GetSysReportData 的内部参数对象。"""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    form_id: str = Field(
        ...,
        description="报表 formId。已实测确认：科目余额表=GL_RPT_AccountBalance、"
                    "总账账龄分析表=GL_AgingSchedule（无 RPT_ 前缀）。"
                    "其余报表（核算维度余额表/数量金额总账/日报表/多账簿系列/试算平衡表/"
                    "现金流量表/现金流量查询/报表项目 KDS_RptItem 等）formId 需在 BOS/ApiDoc 逐张查证。",
    )
    data: dict = Field(
        ...,
        description="透传给 GetSysReportData 的 model 对象（HTTP data 表单字段的 JSON 字符串内容），"
                    "含 FieldKeys / Model(过滤) / StartRow / Limit 等。字段名依具体报表而定。"
                    "科目余额表(GL_RPT_AccountBalance)权威结构（金蝶开发者社区官方案例 + 2026-08-05 实测）："
                    '{"FieldKeys":"FBALANCEID,FBALANCENAME,FDEBIT,FCREDIT,FENDDEBIT,FENDCREDIT",'
                    '"SchemeId":"","StartRow":0,"Limit":10,'
                    '"IsVerifyBaseDataField":"true","FilterString":[],'
                    '"Model":{"FACCTBOOKID":{"FNumber":"<账簿编码,如001>"},'
                    '"FCURRENCY":"1","FSTARTYEAR":<年>,"FSTARTPERIOD":<起始期间>,"FENDYEAR":<年>,'
                    '"FENDPERIOD":<结束期间>,"FBALANCELEVEL":<级次,1=top,0=全部+需SHOWFULLNAME=true>,'
                    '"FSHOWDETAIL":false,"FFORBIDBALANCE":true,'
                    '"FBALANCEZERO":true,"FPERIODNOBALANCE":true,"FYEARNOBALANCE":true,'
                    '"FSHOWFULLNAME":true}}。'
                    "⚠️ FieldKeys 必须是报表真实列 Key（猜的列名会触发服务端 totalWidth 渲染错误）。"
                    "FBALANCELEVEL=0 表示全部级次，但此时必须 FSHOWFULLNAME=true 才能避开"
                    "AccountBalanceStatement.UpdateAcctName 的 PadLeft(-N) 崩溃。"
                    "💡 0 行结果不代表查询失败——可能是该账簿/期间 T_GL_BALANCE 本身无数据"
                    "（如测试账套 book '001' 金蝶蓝海科技 只有 2020 年演示数据，2026 年返回 0 行是正常）。",
    )


@mcp.tool(
    name="kingdee_query_report",
    annotations={"title": "财务报表/账表查询(GetSysReportData)", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": False}
)
async def kingdee_query_report(params: ReportQueryInput) -> str:
    """通过金蝶 WebAPI **GetSysReportData（查询报表数据）** 查询任意总账/财务报表。

    端点：Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.GetSysReportData.common.kdsvc
    （实测确认：formid 必须作为独立 HTTP 表单字段、data 为内层参数的 JSON 字符串。
    此前"表单标识为空"的根因是 formid 被嵌进了 data JSON 对象；KDSReportAPIService
    端点实测也一律 Unknown Error，不可用。）

    请求体为 HTTP 双字段：formid = 报表标识；data = JSON 字符串（即本工具 params.data）。
    model 典型结构：FieldKeys(返回字段) + Model(过滤条件) + StartRow/Limit(分页)。
    与单据查询(ExecuteBillQuery)不同，报表分页用 StartRow/Limit，**不是** PageIndex/PageSize；
    账簿用 FACCTBOOKID.FNumber（按编码，如 "001"）；期间用
    FSTARTYEAR/FSTARTPERIOD/FENDYEAR/FENDPERIOD，层级用 FBALANCELEVEL。
    ⚠️ FieldKeys 必须是报表真实列 Key——猜的列名会触发服务端 totalWidth 渲染错误；
    FBALANCELEVEL=0（全部级次）时**必须**配 FSHOWFULLNAME=true，否则
    AccountBalanceStatement.UpdateAcctName 会因 PadLeft(-N) 抛 "totalWidth 要求非负数"。
    💡 0 行结果通常是该账簿/期间 T_GL_BALANCE 本身无数据，并非查询失败
    （book '001' 金蝶蓝海科技只有 2020 年演示数据，2026 年返回 0 行属于正常）。

    已实测确认的报表 formId（财务会计 → 总账）：
      - 科目余额表   = GL_RPT_AccountBalance
      - 总账账龄分析表 = GL_AgingSchedule（注意：无 RPT_ 前缀）
    其余报表 formId 需在 BOS/ApiDoc 逐张查证（核算维度余额表、数量金额总账、日报表、
    多账簿系列、试算平衡表、现金流量表、现金流量查询、报表项目 KDS_RptItem 等）。

    params.data（model）权威结构——科目余额表（金蝶开发者社区官方案例 + 2026-08-05 实测
    book '001' 金蝶蓝海科技 → 2020 年 2 月 期初/本期/本年累计/期末数据完整 72 行）：
      {"FieldKeys":"FBALANCEID,FBALANCENAME,FACCTTYPE,FACCTGROUP,FCyName,"
                    "FBEGINDEBIT,FBEGINCREDIT,FDEBIT,FCREDIT,"
                    "FYTDDEBIT,FYTDCREDIT,FENDDEBIT,FENDCREDIT",
       "SchemeId":"","StartRow":0,"Limit":10,
       "IsVerifyBaseDataField":"true","FilterString":[],
       "Model":{"FACCTBOOKID":{"FNumber":"001"},"FCURRENCY":"1",
                "FSTARTYEAR":2020,"FSTARTPERIOD":2,"FENDYEAR":2020,"FENDPERIOD":2,
                "FBALANCELEVEL":1,"FSHOWDETAIL":false,"FFORBIDBALANCE":true,
                "FBALANCEZERO":true,"FPERIODNOBALANCE":true,"FYEARNOBALANCE":true,
                "FSHOWFULLNAME":true}}

    返回：金蝶原始 JSON（含报表数据 Rows），前端/调用方按需解析。

    Raises/Returns:
        str: JSON（成功为报表数据；失败为错误 JSON）
    """
    try:
        inner = params.data
        # 实测确认：HTTP 双字段 formid + data(JSON字符串)，_post 的 report 分支实现
        result = await _post("report", (params.form_id, inner))
        return _fmt(result)
    except Exception as e:
        return _err(e, op="report")


# ─────────────────────────────────────────────
# 入口函数
# ─────────────────────────────────────────────
def _run_check() -> int:
    """跑一次登录验证当前环境变量配置是否正确，返回 exit code"""
    import asyncio

    required = {
        "KINGDEE_SERVER_URL": SERVER_URL,
        "KINGDEE_ACCT_ID":    ACCT_ID,
        "KINGDEE_USERNAME":   USERNAME,
        "KINGDEE_PASSWORD":   PASSWORD,
    }
    missing = [k for k, v in required.items() if not v or v == "http://your-server/k3cloud/"]
    if missing:
        print("[FAIL] 缺少环境变量: " + ", ".join(missing))
        print("      本服务仅支持账号密码登录(ValidateUser)，需配置以上四项，"
              "第三方应用授权(APP_ID/APP_SEC)已不再使用。")
        return 1

    print(f"[INFO] 服务器: {SERVER_URL}")
    print(f"[INFO] 账套: {ACCT_ID}  用户: {USERNAME}  登录方式: 账号密码(ValidateUser)")
    print("[INFO] 正在尝试登录金蝶...")
    try:
        sid = asyncio.run(_login())
        print(f"[OK] 登录成功，SessionId: {sid[:12]}...")
        print("[OK] 配置正确，可在 MCP 客户端中使用。")
        return 0
    except httpx.HTTPError as e:
        print(f"[FAIL] 网络错误: {e}")
        print("       请检查 KINGDEE_SERVER_URL 是否可访问、是否含 /k3cloud/ 后缀。")
        return 2
    except RuntimeError as e:
        print(f"[FAIL] {e}")
        print("       请检查 ACCT_ID / USERNAME / PASSWORD 是否正确，账号是否被禁用。")
        return 3
    except Exception as e:
        print(f"[FAIL] 未知错误: {type(e).__name__}: {e}")
        return 4


# ─────────────────────────────────────────────
# 管理中心：列出 / 创建数据中心（账套）
# 业务 WebAPI 不能创建账套。创建走管理中心 HTML5 向导 BOS_DataCenterSqlServer。
# ─────────────────────────────────────────────

_MC_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Referer": "http://localhost:8000/html5/",
}
_MC_CALL = "Kingdee.BOS.ServiceFacade.ServicesStub.DynamicForm.DynamicFormService.Call.common.kdsvc"
_MC_LOGIN = "Kingdee.BOS.ServiceFacade.ServicesStub.User.UserService.ValidateLoginInfo.common.kdsvc"
_MC_LIST = "Kingdee.BOS.ServiceFacade.ServicesStub.Account.AccountService.GetDataCenterList.common.kdsvc"
_MC_FORM = "BOS_DataCenterSqlServer"


def _mc_base_url() -> str:
    """管理中心地址。优先 KINGDEE_MC_URL，否则用业务地址的主机加 8000 端口。"""
    explicit = (os.getenv("KINGDEE_MC_URL") or "").strip()
    if explicit:
        return explicit if explicit.endswith("/") else explicit + "/"
    server = (_env_cfg("SERVER_URL") or SERVER_URL or "").strip()
    parsed = urlparse(server)
    host = parsed.hostname or "localhost"
    scheme = parsed.scheme or "http"
    return f"{scheme}://{host}:8000/"


def _mc_actions(payload: Any) -> list:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


def _mc_messages(payload: Any) -> list[str]:
    messages = []
    for item in _mc_actions(payload):
        name = item.get("actionname")
        params = item.get("params") or []
        first = params[0] if params and isinstance(params[0], dict) else {}
        if name in ("ShowErrMsg", "ShowMessage", "showConfirm", "ShowWarnningMsg"):
            text = first.get("errorInfo") or first.get("msg") or first.get("errorTitle") or ""
            if text:
                messages.append(str(text))
    return messages


def _mc_errors(payload: Any) -> list[str]:
    errors = []
    for item in _mc_actions(payload):
        if item.get("actionname") != "ShowErrMsg":
            continue
        params = item.get("params") or []
        first = params[0] if params and isinstance(params[0], dict) else {}
        text = first.get("errorInfo") or first.get("errorTitle") or "管理中心返回错误"
        errors.append(str(text).strip())
    if isinstance(payload, dict) and payload.get("kd_error"):
        errors.append(str(payload.get("message") or "管理中心返回非 JSON"))
    if isinstance(payload, str) and payload.startswith("response_error:"):
        errors.append(payload[:300])
    return errors


def _mc_warnings(payload: Any) -> list[dict]:
    warnings = []
    for item in _mc_actions(payload):
        if item.get("actionname") not in ("ShowWarnningMsg", "showConfirm"):
            continue
        params = item.get("params") or []
        if params and isinstance(params[0], dict) and params[0].get("id"):
            warnings.append(params[0])
    return warnings


def _mc_change(key: str, value: Any) -> dict:
    return {"Key": key, "Row": -1, "Value": value}


async def _mc_post(client: httpx.AsyncClient, path: str, parameters: list) -> Any:
    resp = await client.post(_mc_base_url() + path, json={"parameters": parameters})
    resp.raise_for_status()
    text = (resp.text or "").strip()
    if text.startswith("response_error:"):
        return text
    # 💡 REMEMBER: 管理中心部分只读接口返回裸字符串或 True/False，不是 JSON
    if text in ("True", "true"):
        return True
    if text in ("False", "false"):
        return False
    if text[:1] in "{[\"":
        return _safe_json(resp)
    if text:
        return text
    return _safe_json(resp)


async def _mc_form_call(client: httpx.AsyncClient, service: str, page_id: str, method: str, args: list) -> Any:
    return await _mc_post(client, _MC_CALL, [service, page_id, method, args])


async def _mc_login(client: httpx.AsyncClient) -> None:
    """登录管理中心。失败不重试，避免锁住 Administrator。"""
    username = (os.getenv("KINGDEE_MC_USERNAME") or "Administrator").strip()
    password = os.getenv("KINGDEE_MC_PASSWORD") or ""
    if not password:
        raise RuntimeError("未配置 KINGDEE_MC_PASSWORD，无法登录管理中心。")
    # 💡 REMEMBER: 管理中心无浏览器头会 302 到 /403.html；LoginMgtCenter 会报密码错误，ValidateLoginInfo + AcctID 999 才能登录
    await client.get(_mc_base_url() + "html5/")
    lcid_raw = _env_cfg("LCID")
    lcid = int(lcid_raw) if lcid_raw else LCID
    payload = {
        "Username": username,
        "Password": password,
        "AcctID": "999",
        "Lcid": lcid,
        "AuthenticateType": 1,
        "ValidationCode": "",
        "EncyptType": 1,
        "PasswordIsEncrypted": False,
    }
    data = await _mc_post(client, _MC_LOGIN, ["", payload])
    if not isinstance(data, dict) or data.get("LoginResultType") != 1:
        msg = data.get("Message") if isinstance(data, dict) else str(data)[:200]
        raise RuntimeError(
            f"管理中心登录失败: {msg}。不要重试错误密码，连续失败会锁定 Administrator。"
        )


async def _mc_list_data_centers(client: httpx.AsyncClient) -> list[dict]:
    data = await _mc_post(client, _MC_LIST, [])
    if isinstance(data, str):
        raise RuntimeError(data[:300])
    if not isinstance(data, list):
        raise RuntimeError("管理中心未返回数据中心列表")
    rows = []
    for item in data:
        if not isinstance(item, dict):
            continue
        rows.append({
            "id": item.get("Id") or item.get("id"),
            "number": item.get("Number") or item.get("number"),
            "name": item.get("Name") or item.get("name"),
            "acct_type": item.get("AcctType"),
            "db_type": item.get("DBType"),
        })
    return rows


def _mc_client(timeout: float) -> httpx.AsyncClient:
    # 💡 REMEMBER: httpx 0.28+ 默认 HTTP/2，金蝶不支持，必须显式传 http1=True，否则全 502
    return httpx.AsyncClient(
        timeout=timeout,
        proxy=None,
        headers=_MC_HEADERS,
        transport=httpx.AsyncHTTPTransport(http1=True),
    )


class ListDataCentersInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")


class CreateDataCenterInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    number: str = Field(..., description="数据中心编码，如 002")
    name: str = Field(..., description="数据中心名称")
    database_server: str = Field(default="localhost", description="SQL Server 地址")
    dba_user: str = Field(default="", description="数据库管理员用户。留空则读 KINGDEE_MC_DBA_USER，再留空则用 sa")
    dba_password: str = Field(default="", description="数据库管理员密码。留空则读 KINGDEE_MC_DBA_PASSWORD")
    db_user: str = Field(default="", description="账套连接 SQL Server 的登录名。留空则读 MCP_SQLSERVER_USER")
    db_password: str = Field(default="", description="账套连接密码。留空则读 MCP_SQLSERVER_PASSWORD")
    database_name: str = Field(default="", description="业务库名。留空则用向导生成的名称")
    database_path: str = Field(default=r"C:\KingdeeData", description="数据库文件目录")
    database_log_path: str = Field(default="", description="日志文件目录。留空则与 database_path 相同")
    acct_type: str = Field(default="10", description="数据中心类型，标准业务中心为 10")
    sys_timezone: str = Field(default="1078_SYS", description="时区编码，默认 1078_SYS（UTC+08:00）")
    language: str = Field(default="2052", description="语言，默认 2052")
    create_log: bool = Field(default=True, description="是否同时创建日志库")
    run_task: bool = Field(default=True, description="是否启用执行计划")
    confirm_high_privilege_user: bool = Field(
        default=False,
        description="连接用户是 sa 时，管理中心会警告。设为 true 才继续创建",
    )


@mcp.tool(
    name="kingdee_list_data_centers",
    annotations={"title": "列出数据中心", "readOnlyHint": True, "destructiveHint": False,
                 "idempotentHint": True, "openWorldHint": True}
)
async def kingdee_list_data_centers(params: ListDataCentersInput) -> str:
    """列出管理中心里已注册的数据中心（账套）。

    不需要业务账套登录。请求管理中心 `GetDataCenterList`。
    返回编码、名称、账套 ID，不含数据库密码。

    管理中心地址读 `KINGDEE_MC_URL`，未配置时由 `KINGDEE_SERVER_URL` 的主机加端口 8000 推出。
    """
    try:
        async with _mc_client(30) as client:
            await client.get(_mc_base_url() + "html5/")
            rows = await _mc_list_data_centers(client)
        return _fmt({"count": len(rows), "mc_url": _mc_base_url(), "data_centers": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(
    name="kingdee_create_data_center",
    annotations={"title": "创建数据中心", "readOnlyHint": False, "destructiveHint": False,
                 "idempotentHint": False, "openWorldHint": True}
)
async def kingdee_create_data_center(params: CreateDataCenterInput) -> str:
    """在管理中心创建 SQL Server 数据中心（账套）。

    走管理中心向导 `BOS_DataCenterSqlServer`：登录、填写数据库连接、下一步、完成。
    创建标准账套通常要十几分钟。成功后可用 `kingdee_list_data_centers` 看到新编码。

    需要 `KINGDEE_MC_PASSWORD`。数据库管理员密码读参数或 `KINGDEE_MC_DBA_PASSWORD`。
    账套连接用户读参数或 `MCP_SQLSERVER_USER` / `MCP_SQLSERVER_PASSWORD`。
    时区默认 `1078_SYS`。向导进入第二步时会改成服务器操作系统时区，工具会再写回指定时区。
    """
    dba_user = params.dba_user or os.getenv("KINGDEE_MC_DBA_USER") or "sa"
    dba_password = params.dba_password or os.getenv("KINGDEE_MC_DBA_PASSWORD") or ""
    db_user = params.db_user or os.getenv("MCP_SQLSERVER_USER") or ""
    db_password = params.db_password or os.getenv("MCP_SQLSERVER_PASSWORD") or ""
    log_path = params.database_log_path or params.database_path
    if not dba_password:
        return _fmt({"success": False, "error": "缺少数据库管理员密码。传入 dba_password 或设置 KINGDEE_MC_DBA_PASSWORD。"})
    if not db_user or not db_password:
        return _fmt({"success": False, "error": "缺少账套连接的 SQL 用户和密码。传入 db_user/db_password 或设置 MCP_SQLSERVER_USER/MCP_SQLSERVER_PASSWORD。"})
    if dba_user.lower() == "sa" and db_user.lower() == "sa" and not params.confirm_high_privilege_user:
        return _fmt({
            "success": False,
            "error": "账套连接用户是 sa。管理中心会要求确认。改用低权限用户，或设置 confirm_high_privilege_user=true。",
        })

    try:
        async with _mc_client(1800) as client:
            await _mc_login(client)
            existing = await _mc_list_data_centers(client)
            if any(str(row.get("number")) == params.number for row in existing):
                return _fmt({"success": False, "error": f"数据中心编码 {params.number} 已存在", "data_centers": existing})

            cfg = await _mc_post(client, _MC_CALL, [
                "FormMetaDataService", _MC_FORM, "GetDynamicFormConfig", [{"formID": _MC_FORM}],
            ])
            if not isinstance(cfg, dict) or not cfg.get("pageId"):
                raise RuntimeError("无法打开创建数据中心向导")
            page_id = cfg["pageId"]
            service = cfg.get("serviceName") or "service500"
            loaded = await _mc_form_call(client, service, page_id, "LoadData", [])
            load_errors = _mc_errors(loaded)
            if load_errors:
                raise RuntimeError("；".join(load_errors))

            step1 = [{},
                _mc_change("FDatabaseserver", params.database_server),
                _mc_change("FAuthenticate", "SqlServer"),
                _mc_change("FDBAUser", dba_user),
                _mc_change("FDBAPwd", dba_password),
                _mc_change("FUser", db_user),
                _mc_change("FPwd", db_password),
            ]
            # 💡 REMEMBER: ButtonClick 的参数是 key、menuKey、postData；少传 postData 时向导读不到已填字段
            nxt = await _mc_form_call(client, service, page_id, "ButtonClick", ["FNext", "", step1])
            warnings = _mc_warnings(nxt)
            if warnings and not params.confirm_high_privilege_user:
                return _fmt({
                    "success": False,
                    "error": warnings[0].get("msg") or "管理中心要求确认后才能继续",
                    "need_confirm": True,
                })
            for warning in warnings:
                confirmed = await _mc_form_call(
                    client, service, page_id, "AfterConfirm", [warning.get("id"), 6],
                )
                confirm_errors = _mc_errors(confirmed)
                if confirm_errors:
                    raise RuntimeError("；".join(confirm_errors))
                nxt = confirmed
            next_errors = _mc_errors(nxt)
            if next_errors:
                raise RuntimeError("；".join(next_errors))

            step2_fields = [
                ("FNumber", params.number),
                ("FName", params.name),
                ("FAcctType", params.acct_type),
                ("FDatabasePath", params.database_path),
                ("FDatabaseLogPath", log_path),
                ("FLanguage", params.language),
                ("FSysTimeZone", params.sys_timezone),
                ("FChkCreateLog", params.create_log),
                ("FRunTask", params.run_task),
            ]
            if params.database_name:
                step2_fields.append(("FDatabaseName", params.database_name))
            for key, value in step2_fields:
                updated = await _mc_form_call(
                    client, service, page_id, "UpdateValue", [key, value, -1, [{}]],
                )
                update_errors = _mc_errors(updated)
                if update_errors:
                    raise RuntimeError(f"写入 {key} 失败：" + "；".join(update_errors))

            # 💡 REMEMBER: 完成时再把 FSysTimeZone 编码放进 postData，查找字段会被清空，向导报「系统时区未填」
            finish_data = [{}, *[
                _mc_change(key, value) for key, value in step2_fields if key != "FSysTimeZone"
            ]]
            finished = await _mc_form_call(
                client, service, page_id, "ButtonClick", ["FFinish", "", finish_data],
            )
            finish_errors = _mc_errors(finished)
            if finish_errors:
                raise RuntimeError("；".join(finish_errors))
            pending = _mc_warnings(finished)
            seen_confirms = set()
            while pending:
                warning = pending.pop(0)
                confirm_id = warning.get("id")
                if not confirm_id or confirm_id in seen_confirms:
                    continue
                seen_confirms.add(confirm_id)
                msg = str(warning.get("msg") or "")
                if "sa" in msg.lower() and not params.confirm_high_privilege_user:
                    return _fmt({"success": False, "error": msg, "need_confirm": True})
                finished = await _mc_form_call(
                    client, service, page_id, "AfterConfirm", [confirm_id, 6],
                )
                finish_errors = _mc_errors(finished)
                if finish_errors:
                    raise RuntimeError("；".join(finish_errors))
                pending.extend(_mc_warnings(finished))
                if len(seen_confirms) > 5:
                    raise RuntimeError("管理中心确认次数过多，已停止创建")

            # 💡 REMEMBER: FFinish 确认后列表不会立刻出现新账套，业务库初始化完成前 GetDataCenterList 仍只有旧账套
            match = None
            created = []
            for _ in range(90):
                created = await _mc_list_data_centers(client)
                match = next((row for row in created if str(row.get("number")) == params.number), None)
                if match:
                    break
                await asyncio.sleep(10)
            if not match:
                return _fmt({
                    "success": False,
                    "error": "向导已提交，但列表里还没有这个数据中心",
                    "messages": _mc_messages(finished),
                    "data_centers": created,
                })
            return _fmt({
                "success": True,
                "number": match.get("number"),
                "name": match.get("name"),
                "id": match.get("id"),
                "messages": _mc_messages(finished),
            })
    except Exception as e:
        return _err(e)


_MC_SECRET_MARKERS = (
    "password", "pwd", "connectstring", "machinekey", "publickey", "secret", "token",
)
_MC_READS = {
    "by_number": "Kingdee.BOS.MC.ServiceFacade.ServicesStub.ManagementCenterCloudService.GetDataCenterByNumber.common.kdsvc",
    "version": "Kingdee.BOS.MC.ServiceFacade.ServicesStub.ManagementCenterService.GetDataCenterVersionInfo.common.kdsvc",
    "database": "Kingdee.BOS.MC.ServiceFacade.ServicesStub.ManagementCenterService.GetDataBaseName.common.kdsvc",
    "db_status": "Kingdee.BOS.ServiceFacade.ServicesStub.Account.AccountService.GetDataCenterDBStatus.common.kdsvc",
    "run_task": "Kingdee.BOS.MC.ServiceFacade.ServicesStub.ManagementCenterService.IsDBAllowRunTask.common.kdsvc",
    "product": "Kingdee.BOS.ServiceFacade.ServicesStub.DataCenterService.GetProductVersion.common.kdsvc",
    "packages": "Kingdee.BOS.MC.ServiceFacade.ServicesStub.PackageMgtService.GetInstalledPackages.common.kdsvc",
    "env": "Kingdee.BOS.MC.ServiceFacade.ServicesStub.PackageMgtService.GetEnvVersion.common.kdsvc",
    "license": "Kingdee.BOS.MC.ServiceFacade.ServicesStub.LicenseService.GetLicenseType.common.kdsvc",
    "has_license": "Kingdee.BOS.MC.ServiceFacade.ServicesStub.ManagementCenterService.CheckIsExistsLicense.common.kdsvc",
    "health": "Kingdee.BOS.MC.ServiceFacade.ServicesStub.HealthCenter.ITManagementAssessmentService.GetCurrentAssessmentResult.common.kdsvc",
    "public_cloud": "Kingdee.BOS.ServiceFacade.ServicesStub.Account.AccountService.IsDeployAsPublicCloud.common.kdsvc",
    "management": "Kingdee.BOS.ServiceFacade.ServicesStub.Account.AccountService.GetManagementDataCenterList.common.kdsvc",
    "log_db": "Kingdee.BOS.MC.ServiceFacade.ServicesStub.ManagementCenterService.GetLogDbInfoByDataCenterId.common.kdsvc",
    "business_info": "Kingdee.BOS.MC.ServiceFacade.ServicesStub.DataCenterManagerService.GetBusinessDataCenterInfoList.common.kdsvc",
}


def _mc_redact(value: Any) -> Any:
    """去掉管理中心响应里的密码、连接串和机器密钥。"""
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if any(marker in str(key).lower() for marker in _MC_SECRET_MARKERS):
                continue
            cleaned[key] = _mc_redact(item)
        return cleaned
    if isinstance(value, list):
        return [_mc_redact(item) for item in value]
    return value


def _mc_public_dc(item: dict) -> dict:
    return {
        "id": item.get("Id") or item.get("id"),
        "number": item.get("Number") or item.get("number"),
        "name": item.get("Name") or item.get("name"),
        "acct_type": item.get("AcctType"),
        "db_type": item.get("DBType"),
        "run_task": item.get("RunTask"),
    }


async def _mc_read(path_key: str, parameters: list, login: bool = False) -> Any:
    async with _mc_client(60) as client:
        await client.get(_mc_base_url() + "html5/")
        if login:
            await _mc_login(client)
        data = await _mc_post(client, _MC_READS[path_key], parameters)
    if isinstance(data, str) and data.startswith("response_error:"):
        raise RuntimeError(data[:300])
    if isinstance(data, dict) and data.get("kd_error"):
        raise RuntimeError(str(data.get("message") or "管理中心返回错误")[:300])
    return data


async def _mc_resolve_dc(number: str = "", data_center_id: str = "") -> dict:
    async with _mc_client(30) as client:
        await client.get(_mc_base_url() + "html5/")
        rows = await _mc_list_data_centers(client)
    for row in rows:
        if data_center_id and str(row.get("id")) == data_center_id:
            return row
        if number and str(row.get("number")) == number:
            return row
    label = number or data_center_id or "(empty)"
    raise RuntimeError(f"找不到数据中心 {label}")


def _mc_grid(payload: Any, key: str) -> list:
    wanted = key.upper()
    for item in _mc_actions(payload):
        if item.get("actionname") != "UpdateControlStates":
            continue
        for state in item.get("params") or []:
            if not isinstance(state, dict):
                continue
            if str(state.get("key") or "").upper() != wanted:
                continue
            data = state.get("data") or {}
            rows = data.get("rows") if isinstance(data, dict) else None
            return rows if isinstance(rows, list) else []
    return []


def _mc_row_index(rows: list, number: str, data_center_id: str) -> int:
    for index, row in enumerate(rows):
        values = row if isinstance(row, list) else list(row.values()) if isinstance(row, dict) else [row]
        texts = {str(value) for value in values}
        if number in texts or data_center_id in texts:
            return index
    raise RuntimeError(f"表单里没有数据中心 {number or data_center_id}")


async def _mc_open_form(client: httpx.AsyncClient, form_id: str, extra: dict | None = None) -> tuple[str, str, Any]:
    open_param = {"formID": form_id}
    if extra:
        open_param.update(extra)
    # 💡 REMEMBER: 备份/删除/升级/注册的打开参数必须放在 GetDynamicFormConfig 对象顶层，放进 customParams 时插件读不到
    cfg = await _mc_post(client, _MC_CALL, [
        "FormMetaDataService", form_id, "GetDynamicFormConfig", [open_param],
    ])
    if not isinstance(cfg, dict) or not cfg.get("pageId"):
        raise RuntimeError(f"无法打开管理中心表单 {form_id}")
    page_id = cfg["pageId"]
    service = cfg.get("serviceName") or "service500"
    loaded = await _mc_form_call(client, service, page_id, "LoadData", [])
    errors = _mc_errors(loaded)
    if errors:
        raise RuntimeError("；".join(errors))
    return service, page_id, loaded


async def _mc_ack_notices(client: httpx.AsyncClient, loaded: Any) -> None:
    """恢复和注册会弹出第三方配置清除须知。勾选已阅读并保存后才能继续。"""
    for item in _mc_actions(loaded):
        if item.get("actionname") != "showDynamicForm":
            continue
        params = item.get("params") or []
        child = params[0] if params and isinstance(params[0], dict) else {}
        if child.get("formid") != "BOS_THIRDINFOCLEAR" or not child.get("pageId"):
            continue
        service = child.get("serviceName") or "service500"
        page_id = child["pageId"]
        await _mc_form_call(client, service, page_id, "LoadData", [])
        await _mc_form_call(client, service, page_id, "UpdateValue", ["FIsRead", True, -1, [{}]])
        saved = await _mc_form_call(client, service, page_id, "ButtonClick", ["FSAVE", "", [{}, _mc_change("FIsRead", True)]])
        errors = _mc_errors(saved)
        if errors:
            raise RuntimeError("；".join(errors))


async def _mc_confirm_payload(client, service, page_id, payload, allow: bool) -> Any:
    pending = _mc_warnings(payload)
    seen = set()
    current = payload
    while pending:
        warning = pending.pop(0)
        confirm_id = warning.get("id")
        if not confirm_id or confirm_id in seen:
            continue
        if not allow:
            raise RuntimeError(str(warning.get("msg") or "管理中心要求确认后才能继续"))
        seen.add(confirm_id)
        current = await _mc_form_call(client, service, page_id, "AfterConfirm", [confirm_id, 6])
        errors = _mc_errors(current)
        if errors:
            raise RuntimeError("；".join(errors))
        pending.extend(_mc_warnings(current))
        if len(seen) > 6:
            raise RuntimeError("管理中心确认次数过多，已停止")
    return current


def _mc_dba(user: str, password: str) -> tuple[str, str]:
    dba_user = user or os.getenv("KINGDEE_MC_DBA_USER") or "sa"
    dba_password = password or os.getenv("KINGDEE_MC_DBA_PASSWORD") or ""
    return dba_user, dba_password


class DataCenterRefInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    number: str = Field(default="", description="数据中心编码，如 001。与 data_center_id 填一个即可")
    data_center_id: str = Field(default="", description="数据中心 ID。与 number 填一个即可")


class DataCenterNumberInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    number: str = Field(..., description="数据中心编码，如 001")


class EmptyMcInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")


class BackupDataCenterInput(DataCenterRefInput):
    backup_path: str = Field(default=r"C:\KingdeeBackup", description="备份目录，不能是磁盘根目录")
    backup_file_name: str = Field(default="", description="备份文件名。留空则用表单生成的名称")
    dba_user: str = Field(default="", description="数据库管理员。留空则读 KINGDEE_MC_DBA_USER，再留空则用 sa")
    dba_password: str = Field(default="", description="数据库管理员密码。留空则读 KINGDEE_MC_DBA_PASSWORD")


class RestoreDataCenterInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    backup_file: str = Field(..., description="备份文件完整路径")
    number: str = Field(..., description="恢复后的数据中心编码")
    name: str = Field(..., description="恢复后的数据中心名称")
    database_server: str = Field(default="localhost", description="SQL Server 地址")
    database_name: str = Field(default="", description="恢复后的业务库名。留空则用表单默认值")
    dba_user: str = Field(default="", description="数据库管理员")
    dba_password: str = Field(default="", description="数据库管理员密码")
    db_user: str = Field(default="", description="账套连接 SQL 用户")
    db_password: str = Field(default="", description="账套连接密码")
    confirm_restore: bool = Field(default=False, description="恢复会覆盖或新建数据库。必须显式设为 true")
    confirm_number: str = Field(default="", description="再次填写要恢复的数据中心编码，必须与 number 相同")


class DeleteDataCenterInput(DataCenterRefInput):
    dba_user: str = Field(default="", description="数据库管理员")
    dba_password: str = Field(default="", description="数据库管理员密码")
    confirm_delete: bool = Field(default=False, description="删除不可恢复。必须显式设为 true")
    confirm_number: str = Field(default="", description="再次填写要删除的数据中心编码")


class RegisterDataCenterInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    number: str = Field(..., description="要注册的数据中心编码")
    name: str = Field(..., description="要注册的数据中心名称")
    database_name: str = Field(..., description="已存在的业务库名")
    database_server: str = Field(default="localhost", description="SQL Server 地址")
    db_user: str = Field(default="", description="账套连接 SQL 用户")
    db_password: str = Field(default="", description="账套连接密码")
    run_task: bool = Field(default=True, description="是否启用执行计划")
    confirm_high_privilege_user: bool = Field(default=False, description="连接用户是 sa 时必须设为 true")


class UpgradeDataCenterInput(DataCenterRefInput):
    confirm_upgrade: bool = Field(default=False, description="升级会改库并可能重启站点。必须显式设为 true 才执行")
    confirm_number: str = Field(default="", description="再次填写要升级的数据中心编码")


async def _mc_require_dc(params: DataCenterRefInput) -> dict:
    if not params.number and not params.data_center_id:
        raise RuntimeError("请提供 number 或 data_center_id")
    return await _mc_resolve_dc(params.number, params.data_center_id)


@mcp.tool(name="kingdee_get_data_center_by_number", annotations={"title": "按编码查数据中心", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_get_data_center_by_number(params: DataCenterNumberInput) -> str:
    """按编码查询一个已注册数据中心。不返回数据库密码。"""
    try:
        data = await _mc_read("by_number", [params.number])
        if not isinstance(data, dict):
            return _fmt({"found": False, "number": params.number, "raw": data})
        return _fmt({"found": True, "data_center": _mc_public_dc(data)})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_get_data_center_version", annotations={"title": "查数据中心版本", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_get_data_center_version(params: DataCenterRefInput) -> str:
    """查询数据中心版本和补丁信息。"""
    try:
        dc = await _mc_require_dc(params)
        data = await _mc_read("version", [dc["id"]])
        return _fmt({"number": dc.get("number"), "id": dc.get("id"), "version": _mc_redact(data)})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_get_data_center_database", annotations={"title": "查数据中心业务库名", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_get_data_center_database(params: DataCenterRefInput) -> str:
    """查询数据中心对应的业务库名。"""
    try:
        dc = await _mc_require_dc(params)
        name = await _mc_read("database", [dc["id"]])
        return _fmt({"number": dc.get("number"), "id": dc.get("id"), "database_name": name})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_get_data_center_db_status", annotations={"title": "查数据中心数据库连通", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_get_data_center_db_status(params: DataCenterRefInput) -> str:
    """查询数据中心数据库是否连通。"""
    try:
        dc = await _mc_require_dc(params)
        data = await _mc_read("db_status", [dc["id"]])
        connected = None
        message = ""
        if isinstance(data, dict):
            connected = str(data.get("ISCONNECTSUCCESS")).lower() == "true"
            message = data.get("MESSAGE") or ""
        return _fmt({"number": dc.get("number"), "id": dc.get("id"), "connected": connected, "message": message})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_get_data_center_run_task", annotations={"title": "查是否允许执行计划", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_get_data_center_run_task(params: DataCenterRefInput) -> str:
    """查询数据中心是否允许执行计划。"""
    try:
        dc = await _mc_require_dc(params)
        allowed = await _mc_read("run_task", [dc["id"]])
        return _fmt({"number": dc.get("number"), "id": dc.get("id"), "allow_run_task": allowed})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_get_product_version", annotations={"title": "查产品版本", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_get_product_version(params: EmptyMcInput) -> str:
    """查询管理中心产品版本。"""
    try:
        return _fmt({"product_version": await _mc_read("product", [])})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_get_installed_packages", annotations={"title": "查已安装补丁", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_get_installed_packages(params: DataCenterRefInput) -> str:
    """查询指定数据中心已安装的补丁包。"""
    try:
        dc = await _mc_require_dc(params)
        packages = await _mc_read("packages", [dc["id"]])
        rows = packages if isinstance(packages, list) else []
        return _fmt({
            "number": dc.get("number"),
            "id": dc.get("id"),
            "count": len(rows),
            "packages": [{"id": item.get("Id"), "version": item.get("Version")} for item in rows if isinstance(item, dict)],
        })
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_get_env_version", annotations={"title": "查环境版本", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_get_env_version(params: EmptyMcInput) -> str:
    """查询管理中心各站点版本。"""
    try:
        data = await _mc_read("env", [{}])
        return _fmt({"sites": _mc_redact(data)})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_get_license_type", annotations={"title": "查许可类型", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_get_license_type(params: EmptyMcInput) -> str:
    """查询当前许可类型。"""
    try:
        return _fmt(_mc_redact(await _mc_read("license", [])))
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_check_license", annotations={"title": "查是否已导入许可", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_check_license(params: EmptyMcInput) -> str:
    """查询管理中心是否已导入许可。"""
    try:
        return _fmt({"license_imported": await _mc_read("has_license", [])})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_get_health_assessment", annotations={"title": "查健康评估", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_get_health_assessment(params: EmptyMcInput) -> str:
    """查询管理中心最近一次健康评估结果。"""
    try:
        return _fmt(_mc_redact(await _mc_read("health", [])))
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_is_public_cloud", annotations={"title": "查是否公有云部署", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_is_public_cloud(params: EmptyMcInput) -> str:
    """查询当前环境是否按公有云部署。"""
    try:
        return _fmt({"public_cloud": await _mc_read("public_cloud", [])})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_list_management_data_centers", annotations={"title": "列出管理中心自身账套", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_list_management_data_centers(params: EmptyMcInput) -> str:
    """列出管理中心自身的数据中心，通常是编码 000。"""
    try:
        data = await _mc_read("management", [])
        rows = [_mc_public_dc(item) for item in data if isinstance(item, dict)] if isinstance(data, list) else []
        return _fmt({"count": len(rows), "data_centers": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_get_log_db_info", annotations={"title": "查日志库信息", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_get_log_db_info(params: DataCenterRefInput) -> str:
    """查询数据中心日志库的服务器和库名。密码字段会被去掉。"""
    try:
        dc = await _mc_require_dc(params)
        data = await _mc_read("log_db", [dc["id"]])
        return _fmt({"number": dc.get("number"), "id": dc.get("id"), "log_db": _mc_redact(data)})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_list_business_data_center_info", annotations={"title": "列出业务数据中心库信息", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_list_business_data_center_info(params: EmptyMcInput) -> str:
    """列出业务数据中心的服务器和库名。密码字段会被去掉。"""
    try:
        data = await _mc_read("business_info", [{}])
        rows = []
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                clean = _mc_redact(item)
                rows.append({
                    "id": clean.get("DataCenterID"),
                    "number": clean.get("DataCenterNumber"),
                    "database_name": clean.get("DatabaseEntity"),
                    "server": clean.get("ServerInstance"),
                    "user": clean.get("User"),
                    "acct_type": clean.get("AcctType"),
                })
        return _fmt({"count": len(rows), "data_centers": rows})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_list_backup_logs", annotations={"title": "查备份日志", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
async def kingdee_list_backup_logs(params: EmptyMcInput) -> str:
    """读取管理中心备份日志。需要 KINGDEE_MC_PASSWORD。"""
    try:
        async with _mc_client(60) as client:
            await _mc_login(client)
            service, page_id, loaded = await _mc_open_form(client, "BOS_BackupsLog", {"ArchiveView": "false"})
            rows = _mc_grid(loaded, "FBackupDataCenterLog")
        logs = []
        for row in rows:
            if isinstance(row, list):
                logs.append({
                    "number": row[4] if len(row) > 4 else None,
                    "name": row[5] if len(row) > 5 else None,
                    "backup_file_name": row[6] if len(row) > 6 else None,
                    "server": row[8] if len(row) > 8 else None,
                    "backup_path": row[9] if len(row) > 9 else None,
                    "begin_time": row[10] if len(row) > 10 else None,
                    "end_time": row[11] if len(row) > 11 else None,
                    "description": row[12] if len(row) > 12 else None,
                })
            elif isinstance(row, dict):
                logs.append(_mc_redact(row))
        return _fmt({"count": len(logs), "logs": logs})
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_backup_data_center", annotations={"title": "备份数据中心", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True})
async def kingdee_backup_data_center(params: BackupDataCenterInput) -> str:
    """备份一个数据中心。需要管理中心登录和数据库管理员密码。备份目录不能是磁盘根目录。"""
    dba_user, dba_password = _mc_dba(params.dba_user, params.dba_password)
    if not dba_password:
        return _fmt({"success": False, "error": "缺少数据库管理员密码。传入 dba_password 或设置 KINGDEE_MC_DBA_PASSWORD。"})
    if len(params.backup_path.rstrip("\\/")) <= 2:
        return _fmt({"success": False, "error": "备份路径不能是磁盘根目录"})
    try:
        dc = await _mc_require_dc(params)
        os.makedirs(params.backup_path, exist_ok=True)
        async with _mc_client(1800) as client:
            await _mc_login(client)
            service, page_id, loaded = await _mc_open_form(
                client, "BOS_BackupDataCenter",
                {"FShowAll": "true", "FDataCenterFilter": dc["id"]},
            )
            rows = _mc_grid(loaded, "FEntity_DataCenterList")
            row = _mc_row_index(rows, str(dc.get("number") or ""), str(dc.get("id") or ""))
            file_name = params.backup_file_name
            if not file_name and isinstance(rows[row], list) and len(rows[row]) > 6:
                file_name = str(rows[row][6])
            updates = [
                ("FSelected", True, row),
                ("FBackupFilePath", params.backup_path, row),
                ("FDBAUser", dba_user, row),
                ("FDBAPwd", dba_password, row),
            ]
            if file_name:
                updates.append(("FBackupFileName", file_name, row))
            for key, value, row_index in updates:
                updated = await _mc_form_call(client, service, page_id, "UpdateValue", [key, value, row_index, [{}]])
                errors = _mc_errors(updated)
                if errors:
                    raise RuntimeError(f"写入 {key} 失败：" + "；".join(errors))
            # 💡 REMEMBER: 备份按钮走 MainBarItemClick；ToolBarItemClick 返回空且不会开始备份
            clicked = await _mc_form_call(client, service, page_id, "MainBarItemClick", ["tbDoBackup", [{}]])
            errors = _mc_errors(clicked)
            if errors:
                raise RuntimeError("；".join(errors))
            clicked = await _mc_confirm_payload(client, service, page_id, clicked, True)
            target = os.path.join(params.backup_path, file_name) if file_name else ""
            found = ""
            for _ in range(90):
                if target and (os.path.exists(target) or os.path.exists(target + ".bak")):
                    found = target if os.path.exists(target) else target + ".bak"
                    break
                if os.path.isdir(params.backup_path):
                    matches = [
                        os.path.join(params.backup_path, name)
                        for name in os.listdir(params.backup_path)
                        if file_name and name.startswith(file_name)
                    ]
                    if matches:
                        found = matches[0]
                        break
                await asyncio.sleep(5)
            if not found:
                return _fmt({
                    "success": False,
                    "error": "备份已提交，但目录里还没有备份文件",
                    "number": dc.get("number"),
                    "messages": _mc_messages(clicked),
                })
            return _fmt({
                "success": True,
                "number": dc.get("number"),
                "id": dc.get("id"),
                "backup_file": found,
                "messages": _mc_messages(clicked),
            })
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_restore_data_center", annotations={"title": "恢复数据中心", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
async def kingdee_restore_data_center(params: RestoreDataCenterInput) -> str:
    """从备份文件恢复 SQL Server 数据中心。必须 confirm_restore=true 且 confirm_number 与 number 相同。"""
    if not params.confirm_restore or params.confirm_number != params.number:
        return _fmt({"success": False, "error": "恢复会改数据库。请设置 confirm_restore=true，并让 confirm_number 等于 number。"})
    dba_user, dba_password = _mc_dba(params.dba_user, params.dba_password)
    db_user = params.db_user or os.getenv("MCP_SQLSERVER_USER") or ""
    db_password = params.db_password or os.getenv("MCP_SQLSERVER_PASSWORD") or ""
    if not dba_password or not db_user or not db_password:
        return _fmt({"success": False, "error": "缺少数据库管理员密码或账套连接用户密码。"})
    if not os.path.isfile(params.backup_file):
        return _fmt({"success": False, "error": f"备份文件不存在: {params.backup_file}"})
    try:
        async with _mc_client(1800) as client:
            await _mc_login(client)
            service, page_id, loaded = await _mc_open_form(client, "BOS_RestoreSqlServerDataCenter")
            await _mc_ack_notices(client, loaded)
            fields = [
                ("FDatabaseserver", params.database_server),
                ("FAuthenticate", "SqlServer"),
                ("FDBAUser", dba_user),
                ("FDBAPwd", dba_password),
                ("FSQLServerUser", db_user),
                ("FPwd", db_password),
                ("FDBBackupFile", params.backup_file),
                ("FNumber", params.number),
                ("FName", params.name),
            ]
            if params.database_name:
                fields.append(("FDatabaseName", params.database_name))
            for key, value in fields:
                updated = await _mc_form_call(client, service, page_id, "UpdateValue", [key, value, -1, [{}]])
                errors = _mc_errors(updated)
                if errors:
                    raise RuntimeError(f"写入 {key} 失败：" + "；".join(errors))
            clicked = await _mc_form_call(
                client, service, page_id, "ButtonClick",
                ["FRestore", "", [{}, *[_mc_change(key, value) for key, value in fields]]],
            )
            errors = _mc_errors(clicked)
            if errors:
                raise RuntimeError("；".join(errors))
            clicked = await _mc_confirm_payload(client, service, page_id, clicked, True)
            match = None
            for _ in range(90):
                rows = await _mc_list_data_centers(client)
                match = next((row for row in rows if str(row.get("number")) == params.number), None)
                if match:
                    break
                await asyncio.sleep(10)
            return _fmt({
                "success": bool(match),
                "number": params.number,
                "id": match.get("id") if match else None,
                "messages": _mc_messages(clicked),
                "error": None if match else "恢复已提交，但列表里还没有这个数据中心",
            })
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_delete_data_center", annotations={"title": "删除数据中心", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
async def kingdee_delete_data_center(params: DeleteDataCenterInput) -> str:
    """删除数据中心及其数据库。必须 confirm_delete=true 且 confirm_number 与账套编码相同。删除前应先备份。"""
    try:
        dc = await _mc_require_dc(params)
    except Exception as e:
        return _err(e)
    if not params.confirm_delete or params.confirm_number != str(dc.get("number")):
        return _fmt({"success": False, "error": "删除不可恢复。请设置 confirm_delete=true，并让 confirm_number 等于数据中心编码。"})
    dba_user, dba_password = _mc_dba(params.dba_user, params.dba_password)
    if not dba_password:
        return _fmt({"success": False, "error": "缺少数据库管理员密码。"})
    try:
        async with _mc_client(600) as client:
            await _mc_login(client)
            service, page_id, loaded = await _mc_open_form(
                client, "BOS_DeleteDataCenter",
                {"FDataCenterFilter": dc["id"], "FDatacenterID": dc["id"]},
            )
            rows = _mc_grid(loaded, "FEntity")
            row = _mc_row_index(rows, str(dc.get("number") or ""), str(dc.get("id") or ""))
            for key, value in (("FSelected", True), ("FDBAUSER", dba_user), ("FDBAPDW", dba_password)):
                updated = await _mc_form_call(client, service, page_id, "UpdateValue", [key, value, row if key == "FSelected" else -1, [{}]])
                errors = _mc_errors(updated)
                if errors:
                    raise RuntimeError(f"写入 {key} 失败：" + "；".join(errors))
            clicked = await _mc_form_call(client, service, page_id, "MainBarItemClick", ["tbDelete", [{}]])
            errors = _mc_errors(clicked)
            if errors:
                raise RuntimeError("；".join(errors))
            clicked = await _mc_confirm_payload(client, service, page_id, clicked, True)
            remaining = await _mc_list_data_centers(client)
            gone = all(str(item.get("number")) != str(dc.get("number")) for item in remaining)
            return _fmt({
                "success": gone,
                "number": dc.get("number"),
                "messages": _mc_messages(clicked),
                "error": None if gone else "删除已提交，但列表里仍有这个数据中心",
            })
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_register_data_center", annotations={"title": "注册已有 SQL Server 数据中心", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True})
async def kingdee_register_data_center(params: RegisterDataCenterInput) -> str:
    """把已有 SQL Server 业务库注册成数据中心。需要管理中心登录。"""
    db_user = params.db_user or os.getenv("MCP_SQLSERVER_USER") or ""
    db_password = params.db_password or os.getenv("MCP_SQLSERVER_PASSWORD") or ""
    if not db_user or not db_password:
        return _fmt({"success": False, "error": "缺少账套连接的 SQL 用户和密码。"})
    if db_user.lower() == "sa" and not params.confirm_high_privilege_user:
        return _fmt({"success": False, "error": "账套连接用户是 sa。改用低权限用户，或设置 confirm_high_privilege_user=true。"})
    try:
        async with _mc_client(300) as client:
            await _mc_login(client)
            existing = await _mc_list_data_centers(client)
            if any(str(row.get("number")) == params.number for row in existing):
                return _fmt({"success": False, "error": f"数据中心编码 {params.number} 已存在"})
            # 💡 REMEMBER: 注册表单 OnInitialize 用 Enum.Parse 读 CreateType，缺这个参数会报 Value cannot be null
            service, page_id, loaded = await _mc_open_form(
                client, "BOS_RegisterSqlServerDataCenter", {"CreateType": "Register"},
            )
            await _mc_ack_notices(client, loaded)
            fields = [
                ("FDatabaseserver", params.database_server),
                ("FAuthenticate", "SqlServer"),
                ("FSQLServerUser", db_user),
                ("FPwd", db_password),
                ("FDatabaseName", params.database_name),
                ("FNumber", params.number),
                ("FName", params.name),
                ("FRunTask", params.run_task),
            ]
            for key, value in fields:
                updated = await _mc_form_call(client, service, page_id, "UpdateValue", [key, value, -1, [{}]])
                errors = _mc_errors(updated)
                if errors:
                    raise RuntimeError(f"写入 {key} 失败：" + "；".join(errors))
            clicked = await _mc_form_call(
                client, service, page_id, "ButtonClick",
                ["FOK", "", [{}, *[_mc_change(key, value) for key, value in fields]]],
            )
            warnings = _mc_warnings(clicked)
            if warnings and not params.confirm_high_privilege_user and any("sa" in str(item.get("msg") or "").lower() for item in warnings):
                return _fmt({"success": False, "error": warnings[0].get("msg"), "need_confirm": True})
            errors = _mc_errors(clicked)
            if errors:
                raise RuntimeError("；".join(errors))
            clicked = await _mc_confirm_payload(client, service, page_id, clicked, True)
            match = None
            for _ in range(30):
                rows = await _mc_list_data_centers(client)
                match = next((row for row in rows if str(row.get("number")) == params.number), None)
                if match:
                    break
                await asyncio.sleep(5)
            return _fmt({
                "success": bool(match),
                "number": params.number,
                "id": match.get("id") if match else None,
                "messages": _mc_messages(clicked),
                "error": None if match else "注册已提交，但列表里还没有这个数据中心",
            })
    except Exception as e:
        return _err(e)


@mcp.tool(name="kingdee_upgrade_data_center", annotations={"title": "升级数据中心", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
async def kingdee_upgrade_data_center(params: UpgradeDataCenterInput) -> str:
    """打开升级向导。未确认时只返回检查结果和待升级包；confirm_upgrade=true 且 confirm_number 匹配时才执行升级。"""
    try:
        dc = await _mc_require_dc(params)
        async with _mc_client(1800) as client:
            await _mc_login(client)
            # 💡 REMEMBER: 升级向导 BeforeBindData 读取 FDatacenterID 和 DataCenterNum，缺了会报 Value cannot be null
            service, page_id, loaded = await _mc_open_form(
                client, "BOS_UpgradeDataCenter",
                {"FDatacenterID": dc["id"], "DataCenterNum": dc.get("number")},
            )
            preview = {
                "number": dc.get("number"),
                "id": dc.get("id"),
                "packages": _mc_grid(loaded, "FEntityPkg"),
                "checks": _mc_grid(loaded, "FEntityCheckRet"),
                "messages": _mc_messages(loaded),
            }
            if not params.confirm_upgrade or params.confirm_number != str(dc.get("number")):
                preview["success"] = False
                preview["error"] = "尚未执行升级。确认后设置 confirm_upgrade=true，并让 confirm_number 等于数据中心编码。"
                return _fmt(preview)
            finished = await _mc_form_call(client, service, page_id, "ButtonClick", ["FFinish", "", [{}]])
            errors = _mc_errors(finished)
            if errors:
                raise RuntimeError("；".join(errors))
            finished = await _mc_confirm_payload(client, service, page_id, finished, True)
            preview["success"] = True
            preview["messages"] = _mc_messages(finished)
            return _fmt(preview)
    except Exception as e:
        return _err(e)


def main():
    """MCP Server 入口点

    用法:
      kingdee-mcp                              # 默认 stdio 模式（本地 MCP 客户端）
      kingdee-mcp --transport sse              # SSE 远程模式，监听 http://host:port/sse
      kingdee-mcp --transport streamable-http  # Streamable HTTP 远程模式，监听 http://host:port/mcp
    远程模式可用 --host / --port 指定监听地址（默认 127.0.0.1:8000）。
    也支持环境变量 KINGDEE_MCP_TRANSPORT / KINGDEE_MCP_HOST / KINGDEE_MCP_PORT。
    """
    import sys
    import argparse

    if len(sys.argv) > 1 and sys.argv[1] in ("--check", "check"):
        sys.exit(_run_check())

    parser = argparse.ArgumentParser(
        prog="kingdee-mcp",
        description="金蝶云星空 MCP Server (Kingdee Cloud K/3)",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default=os.environ.get("KINGDEE_MCP_TRANSPORT", "stdio"),
        help="传输方式: stdio(默认, 本地) / sse / streamable-http(远程部署用)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("KINGDEE_MCP_HOST", "127.0.0.1"),
        help="sse / streamable-http 监听地址 (默认 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("KINGDEE_MCP_PORT", "8000")),
        help="sse / streamable-http 监听端口 (默认 8000)",
    )
    args = parser.parse_args()

    # run() 不接收 host/port，需设置到 FastMCP 实例的 settings 上
    try:
        mcp.settings.host = args.host
        mcp.settings.port = args.port
    except Exception as e:  # pragma: no cover
        print(f"[WARN] 设置监听地址/端口失败: {e}")

    _run_server(transport=args.transport)


def _run_server(transport: str) -> None:
    """启动 MCP Server，兼容不同 mcp 版本支持的 transport 取值。"""
    try:
        mcp.run(transport=transport)
    except ValueError:
        # 老版本 mcp（<1.9）不支持 streamable-http，回退到 sse / stdio
        fallback = "sse" if transport != "sse" else "stdio"
        print(f"[WARN] 当前 mcp 版本不支持 transport={transport!r}，回退到 {fallback!r}")
        mcp.run(transport=fallback)


if __name__ == "__main__":
    main()
