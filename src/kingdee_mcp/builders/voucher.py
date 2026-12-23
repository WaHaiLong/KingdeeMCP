"""总账凭证（GL_VOUCHER）写入模型构造器。

本模块是把"建凭证踩坑经验"沉淀成工程资产的核心模块，解决两个问题：

1. 查询字段 ≠ Save 字段（本次测试最大的坑）
   - view_bill 返回的字段名是 **PropertyName**（如 ``DEBIT`` / ``CREDIT`` / ``DC``）。
   - save_bill 要求的字段名是 **元数据 Key**（如 ``FDEBIT`` / ``FCREDIT`` / ``FDC``）。
   - 金蝶是元数据驱动：写入结构只能以目标 Form 的 **Metadata/Template** 为准，
     绝不可把 view 的 PropertyName 直接拿去 Save（K3 会静默忽略未知字段 → 金额读不到 → "借贷不等"）。
   因此本模块只产出元数据 Key，调用方无需知道 ``DEBIT`` 还是 ``FDEBIT``。

2. 辅助核算维度 FDetailID 的最小合法形态
   - 正确：``{"FlexN": {"Id": <fid>}}``（如 ``{"Flex10": {"Id": 3}}``）。
   - 错误：带组合 Id、或带 ``*_Id`` / ``OPCODE`` 兄弟键 —— 会让整条分录反序列化失败。
   因此本模块只生成最小 flex 对象，维度用"友好名 → FlexN"映射，避免手抖写出组合 Id。

设计分层（呼应"业务型 MCP"目标）：
   友好的 entries 描述
        ↓ build_voucher_model()   —— 纯函数，字段映射 + 维度映射 + 平衡校验 + 期间推导
   金蝶 Save 内部模型（不含 {"Model":...} 包装）
        ↓ to_save_request()       —— 包成 {"Model": ...}
   save_bill 请求体
        ↓ create_voucher()        —— 异步端到端（校验→保存→反查），依赖 kingdee_mcp.server
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Dict, List, Optional, Union

from kingdee_mcp.builders.base import BusinessBuilder

# ---------------------------------------------------------------------------
# 维度映射表
# ---------------------------------------------------------------------------
# 友好维度名 → Flex 索引的降级速查表已迁入 builders.dimension.FLEX_NAME_TO_INDEX
# （维度解析的天然归属）。本模块继续从 dimension 导入，便于 _resolve_detail_id 复用。
# 主路径始终是 builders.dimension.DimensionResolver 的动态元数据解析，无需硬编码 Flex 位。
from kingdee_mcp.builders.dimension import FLEX_NAME_TO_INDEX

# 科目 → 默认维度字段（已知项；未知科目应走 query_metadata 取 FITEMDETAILID）。
# 仅作"免查元数据"速查；若科目实际维度与之不符，以传入的 dimensions 为准。
ACCOUNT_DEFAULT_FLEX: Dict[str, str] = {
    "1601": "Flex10",   # 固定资产 → 资产类别
}


# ---------------------------------------------------------------------------
# 友好分录描述
# ---------------------------------------------------------------------------
@dataclass
class VoucherEntry:
    """一条凭证分录的友好描述。

    - ``debit`` / ``credit`` 只填其一（借贷必居其一且有值）。
    - ``dimensions``：核算维度，**业务语义**，三种写法都支持：
        * ``{"supplier": "供应商A"}``  —— 维度类型 + 业务名/编码，由 MCP 动态解析 Flex 位与 FID
        * ``{"supplier": 123}``        —— 维度类型 + 已知 FID
        * ``{"Flex4": 123}``           —— 已是 Flex 位 + FID（跳过动态解析）
      空 dict = 自由科目（无维度要求）。
    """

    account: str                              # 科目 FNumber，如 "1601"
    explanation: str = ""
    debit: float = 0.0
    credit: float = 0.0
    currency: str = "PRE001"
    exchange_rate_type: str = "HLTX01_SYS"
    exchange_rate: float = 1.0
    dimensions: Dict[str, Union[str, int]] = field(default_factory=dict)

    def direction(self) -> str:
        """返回元数据 Key ``FDC`` 要求的字符串方向：借方 "1" / 贷方 "-1"。"""
        if self.debit and not self.credit:
            return "1"
        if self.credit and not self.debit:
            return "-1"
        raise ValueError(
            f"分录必须且只能有一方向金额（借贷不能同填或都空）: account={self.account}"
        )

    def amount(self) -> float:
        """返回本条分录的金额绝对值（用于 FAMOUNTFOR / FAmount）。"""
        return float(self.debit) or float(self.credit)


# ---------------------------------------------------------------------------
# 维度解析
# ---------------------------------------------------------------------------
def _resolve_detail_id(dimensions: Dict[str, int]) -> Optional[dict]:
    """把维度字典转成金蝶 ``FDetailID`` 的最小 flex 对象。

    - 友好名 ``{"资产类别": 3}`` → ``{"Flex10": {"Id": 3}}``
    - 原始 flex ``{"Flex10": 3}`` → ``{"Flex10": {"Id": 3}}``
    - 空 dict（自由科目）→ 返回 ``None``（调用方据此决定不输出 FDetailID）

    返回形态严格为 ``{"FlexN": {"Id": fid}}``，不带组合 Id 或 ``*_Id`` / ``OPCODE`` 兄弟键。
    """
    if not dimensions:
        return None
    out: Dict[str, dict] = {}
    for key, val in dimensions.items():
        flex = FLEX_NAME_TO_INDEX.get(key, key)   # 未知 key 视为已是 FlexN
        if not str(flex).startswith("Flex"):
            raise ValueError(
                f"无法识别的核算维度键: {key!r}（应为友好名或 FlexN，如 '供应商' / 'Flex4'）"
            )
        out[str(flex)] = {"Id": int(val)}
    return out or None


# ---------------------------------------------------------------------------
# 动态维度解析（业务语义 → 金蝶 FDetailID 最小 flex 对象）
# ---------------------------------------------------------------------------
# 通用维度解析已迁入 builders.dimension.materialize_fdetail（_to_id / _materialize_one 合并迁入）。
# VoucherBuilder._resolve_fdetails 与 materialize_dimensions 均复用它，无需在凭证模块重复实现。

async def materialize_dimensions(
    entries: List["VoucherEntry"],
    org: str,
    resolver=None,
) -> List[Optional[dict]]:
    """批量把每条分录的业务维度解析成 FDetailID（与 entries 一一对应）。

    通用逻辑已迁入 dimension.materialize_fdetail；此处只做 VoucherEntry -> (account, dimensions) 的适配。
    返回的列表直接传给 ``build_voucher_model(fdetails=...)``。
    """
    if resolver is None:
        from kingdee_mcp.builders.dimension import DimensionResolver
        resolver = DimensionResolver()
    from kingdee_mcp.builders.dimension import materialize_fdetail
    return [await materialize_fdetail(e.account, e.dimensions, org, resolver) for e in entries]


# ---------------------------------------------------------------------------
# 核心：构造 Save 内部模型
# ---------------------------------------------------------------------------
def build_voucher_model(
    *,
    entries: List[VoucherEntry],
    book: str = "001",
    org: str = "100",
    voucher_group: str = "PRE001",
    voucher_group_no: str = "18",
    doc_date: Union[str, date, datetime],
    year: Optional[int] = None,
    period: Optional[int] = None,
    status: str = "Z",
    currency: str = "PRE001",
    fdetails: Optional[List[Optional[dict]]] = None,
) -> dict:
    """构造 GL_VOUCHER 的 Save 内部模型（**不含** ``{"Model": ...}`` 包装）。

    金额/方向字段一律使用元数据 Key（``FDEBIT`` / ``FCREDIT`` / ``FDC``），
    这是 view_bill 的 PropertyName（``DEBIT`` / ``CREDIT`` / ``DC``）之外的另一套命名 ——
    本模块是写入结构唯一权威来源，调用方不应自行拼字段名。

    参数
    ----
    entries      : 至少一条 VoucherEntry。
    book/org     : 账簿 / 组织 FNumber。
    voucher_group: 凭证字 FNumber（如 PRE001=记）。
    doc_date     : 业务日期，用于推导期间；支持 date / datetime / ISO 字符串。
    year/period  : 可显式覆盖推导出的会计年/期（已结账期间不可录）。
    status       : 单据状态，默认 "Z"（创建/未审核，可删改）。
    """
    if not entries:
        raise ValueError("凭证至少需要一条分录")

    # 1) 借贷合法性 + 平衡校验
    for e in entries:
        if (e.debit and e.credit) or (not e.debit and not e.credit):
            raise ValueError(
                f"每条分录借贷只能取其一且有值: account={e.account} debit={e.debit} credit={e.credit}"
            )
    total_debit = round(sum(float(e.debit) for e in entries), 6)
    total_credit = round(sum(float(e.credit) for e in entries), 6)
    if total_debit != total_credit:
        raise ValueError(f"借贷不平衡，无法生成凭证: 借 {total_debit} ≠ 贷 {total_credit}")

    # 2) 期间推导（从 doc_date）+ 日期归一化
    #    无论传入 date / datetime / 字符串，日期-only 一律归一化为 "YYYY-MM-DDT00:00:00"，
    #    与已验证落库的凭证(#182)格式一致，避免 K3 解析歧义。
    if isinstance(doc_date, datetime):
        d = doc_date
        date_str = d.isoformat()
        y, p = d.year, d.month
    elif isinstance(doc_date, date):
        d = doc_date
        date_str = d.isoformat() + "T00:00:00"
        y, p = d.year, d.month
    else:
        s = str(doc_date)
        m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
        if not m:
            raise ValueError("doc_date 字符串须为 ISO 格式 YYYY-MM-DD[...]")
        y, p = int(m.group(1)), int(m.group(2))
        date_str = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}T00:00:00"
    year = year or y
    period = period or p

    # 3) 表头（元数据 Key）
    head = {
        "FAccountBookID": {"FNumber": book},
        "FDate": date_str,
        "FVOUCHERGROUPID": {"FNumber": voucher_group},
        "FVOUCHERGROUPNO": voucher_group_no,
        "FDocumentStatus": status,
        "FBASECURRENCYID": {"FNumber": currency},
        "FACCBOOKORGID": {"FNumber": org},
        "FYEAR": int(year),
        "FPERIOD": int(period),
        "FDEBITTOTAL": total_debit,
        "FCREDITTOTAL": total_credit,
    }

    # 4) 分录（元数据 Key；金额方向用 FDEBIT/FCREDIT/FDC）
    fe: List[dict] = []
    for i, e in enumerate(entries):
        amt = e.amount()
        # 优先用已解析的 fdetails（动态维度映射产物）；否则走旧的同步 _resolve_detail_id
        detail = (fdetails[i] if fdetails is not None else _resolve_detail_id(e.dimensions))
        row: dict = {
            "FEXPLANATION": e.explanation,
            "FACCOUNTID": {"FNumber": e.account},
            "FCURRENCYID": {"FNumber": e.currency},
            "FEXCHANGERATETYPE": {"FNumber": e.exchange_rate_type},
            "FEXCHANGERATE": e.exchange_rate,
            "FDEBIT": float(e.debit),
            "FCREDIT": float(e.credit),
            "FDC": e.direction(),               # 字符串 "1" / "-1"
            "FAMOUNTFOR": amt,                  # 原币金额
            "FAmount": amt,                     # 本位币金额
        }
        if detail is not None:
            row["FDetailID"] = detail           # 最小 flex 对象
        fe.append(row)

    return {**head, "FEntity": fe}


def to_save_request(model: dict) -> dict:
    """包成 save_bill 需要的 ``{"Model": ...}`` 形式（当直接调 _post_raw 时使用）。"""
    return {"Model": model}


# ---------------------------------------------------------------------------
# 端到端（依赖 kingdee_mcp.server 的 _post_raw / _login）
# ---------------------------------------------------------------------------
class VoucherBuilder(BusinessBuilder):
    """GL_VOUCHER 的 BusinessBuilder 实现（框架第一个参考实现）。

    本类只写业务语义：FORM_ID + build_model（委托 build_voucher_model）+ business_checks
    （借贷平衡）+ entry_dimensions（从 VoucherEntry 抽 {account, dimensions}）。
    维度解析 / 校验 / 保存 / 反查 / L2 回归全部复用 BusinessBuilder 基类。
    """

    FORM_ID = "GL_VOUCHER"
    ENTRY_KEY = "FEntity"

    def build_model(self, biz: dict, fdetails: List[Optional[dict]]) -> dict:
        return build_voucher_model(
            entries=biz["entries"], fdetails=fdetails,
            book=biz.get("book", "001"),
            org=biz.get("org", "100"),
            voucher_group=biz.get("voucher_group", "PRE001"),
            voucher_group_no=biz.get("voucher_group_no", "18"),
            doc_date=biz["doc_date"],
            year=biz.get("year"),
            period=biz.get("period"),
            status=biz.get("status", "Z"),
            currency=biz.get("currency", "PRE001"),
        )

    def business_checks(self, model: dict) -> None:
        """本地业务校验：借贷平衡（build_voucher_model 内部已校验，这里做基类要求的本地门）。"""
        dt = model.get("FDEBITTOTAL")
        ct = model.get("FCREDITTOTAL")
        if dt is not None and ct is not None and round(float(dt), 6) != round(float(ct), 6):
            raise ValueError(f"借贷不平衡，无法生成凭证: 借 {dt} != 贷 {ct}")

    def entry_dimensions(self, biz: dict) -> List[Optional[dict]]:
        return [{"account": e.account, "dimensions": e.dimensions} for e in biz["entries"]]


async def create_voucher(
    *,
    entries: List[VoucherEntry],
    book: str = "001",
    org: str = "100",
    voucher_group: str = "PRE001",
    voucher_group_no: str = "18",
    doc_date: Union[str, date, datetime] = None,
    year: Optional[int] = None,
    period: Optional[int] = None,
    status: str = "Z",
    currency: str = "PRE001",
    verify: bool = True,
) -> dict:
    """端到端创建凭证（委托 VoucherBuilder，公开签名与行为不变）。

    调用方只需给 entries，无需知道任何金蝶内部字段名。
    """
    if doc_date is None:
        raise ValueError("create_voucher 必须提供 doc_date")
    builder = VoucherBuilder()
    biz = dict(
        entries=entries, doc_date=doc_date,
        book=book, org=org, voucher_group=voucher_group,
        voucher_group_no=voucher_group_no, year=year, period=period,
        status=status, currency=currency,
    )
    return await builder.create(biz, org=org, validate=verify, verify=verify, clean=False)
