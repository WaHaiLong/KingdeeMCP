"""动态核算维度解析（DimensionResolver）——业务型 MCP 的关键一层。

为什么需要它
------------
凭证分录的辅助核算维度（供应商 / 客户 / 部门 / 存货 …）在金蝶里不是「科目直接带字段」，
而是通过以下链路定位：

    科目 2202.01
        ↓ 查 BD_Account.FItemDetailID
    维度方案 id（FITEMDETAILID）
        ↓ 查 BD_ItemDetail 元数据（FFLEXx 字段的 LookUpObjectFormId）
    哪个 FFLEXx 指向 BD_Supplier
        ↓ 生成 {"FlexX": {"Id": <供应商 FID>}}

调用方（Agent）因此只需写业务语义：

    dimensions = {"supplier": "供应商A"}

MCP 自动完成「供应商 → 哪个 Flex 位 + 值 A 的 FID」的解析。**Agent 完全不知道
FDetailID / Flex4 / Flex10 / FITEMDETAILID 这些内部概念。**

设计要点
--------
1. 主路径（动态）：查科目 → 维度方案 → 元数据读 FFLEXx→FormId → 维度类型。
   换科目（2202.01 / 2203 / 1122 / 6602 / 1601 …）**无需任何硬编码**。
2. 降级路径：元数据不可用时（如演示账套 BD_ItemDetail 无法查询），回退到
   ``FLEX_NAME_TO_INDEX`` 速查表并给出告警——这是「有损降级」，不是「硬编码试错」。
3. 值解析：业务名 / 编码 → 自动查对应基础资料取 FID；已传 int 则原样使用。
4. 全程可注入 ``query_fn`` / ``metadata_fn``，便于脱离真机做单元测试。
"""
from __future__ import annotations

import re
import warnings
from typing import Awaitable, Callable, Dict, List, Optional, Union

# ─────────────────────────────────────────────
# 维度类型（规范名）↔ 金蝶基础资料 FormId
# ─────────────────────────────────────────────
# 规范名同时接受英文与中文别名（见 DIM_NAME_ALIASES）。
DIM_TYPE_TO_FORM: Dict[str, str] = {
    "customer": "BD_Customer",          # 客户
    "supplier": "BD_Supplier",          # 供应商
    "department": "BD_Department",      # 部门
    "employee": "BD_Empinfo",           # 职员
    "material": "BD_Material",          # 存货 / 物料
    "stock": "BD_STOCK",                # 仓库 / 仓位
    "bank": "BD_BANK",                  # 银行
    "project": "BD_Project",            # 项目
    "asset_category": "FA_ASSETTYPE",   # 资产类别（固定资产）
    "cash_flow": "BD_CashFlow",         # 现金流量项目
    "settlement_type": "BD_SettlementType",  # 结算方式
    "cost_item": "BD_CostItem",         # 费用项目
    "position": "BD_Position",          # 职位
}

# 反向：FormId → 规范维度类型（用于解析 BD_ItemDetail 元数据）。
FORM_TO_DIM_TYPE: Dict[str, str] = {v: k for k, v in DIM_TYPE_TO_FORM.items()}

# 规范名 / 中文别名 → 规范名。
DIM_NAME_ALIASES: Dict[str, str] = {
    "supplier": "supplier", "供应商": "supplier",
    "customer": "customer", "客户": "customer",
    "department": "department", "部门": "department",
    "employee": "employee", "职员": "employee", "员工": "employee",
    "material": "material", "存货": "material", "物料": "material",
    "stock": "stock", "仓库": "stock", "仓位": "stock",
    "bank": "bank", "银行": "bank", "银行账号": "bank",
    "project": "project", "项目": "project",
    "asset_category": "asset_category", "资产类别": "asset_category",
    "cash_flow": "cash_flow", "现金流量项目": "cash_flow", "现金流": "cash_flow",
    "settlement_type": "settlement_type", "结算方式": "settlement_type",
    "cost_item": "cost_item", "费用项目": "cost_item", "费用": "cost_item",
    "position": "position", "职位": "position",
}


# ─────────────────────────────────────────────
# 维度名 → Flex 索引（动态解析失败时的降级速查表，非主路径）
# ─────────────────────────────────────────────
# 主路径见 DimensionResolver：查科目→FITEMDETAILID→BD_ItemDetail 元数据动态定位 Flex 位。
# 此处同时收录英文别名，使 Agent 可用 supplier/customer 等。未知 key 仍会被当作已是 FlexN
# 直接使用（便于未来扩展而不必每次改代码）。本表从 voucher 模块迁入（维度解析的天然归属）。
FLEX_NAME_TO_INDEX: Dict[str, str] = {
    "资产类别": "Flex10", "asset_category": "Flex10",
    "供应商": "Flex4", "supplier": "Flex4",
    "客户": "Flex5", "customer": "Flex5",
    "部门": "Flex1", "department": "Flex1",
    "职员": "Flex8", "employee": "Flex8",
    "仓位": "Flex13", "stock": "Flex13",
    "存货": "Flex3", "material": "Flex3",
    "结算方式": "Flex12", "settlement_type": "Flex12",
    "现金流量项目": "Flex21", "cash_flow": "Flex21",   # 现金/银行类科目必填；具体索引以元数据为准
    "银行账号": "Flex11", "bank": "Flex11",
    "项目": "Flex2", "project": "Flex2",
    "税率": "Flex23",
}


def _canon_dim_type(name: str) -> Optional[str]:
    """把任意别名（英文/中文）归一为规范维度类型；无法识别返回 None。"""
    return DIM_NAME_ALIASES.get(str(name).strip())


# ─────────────────────────────────────────────
# 默认 K3 查询（可被子类 / 测试注入替换）
# ─────────────────────────────────────────────
async def _default_query(form_id: str, field_keys: str, filter_string: str,
                         limit: int = 1):
    """默认查询：走 kingdee_mcp.server 的 _post + _query_payload。"""
    import kingdee_mcp.server as srv  # 延迟导入，纯单测可不依赖 server
    return await srv._post(
        "query",
        srv._query_payload(form_id, field_keys, filter_string, "", 0, limit),
    )


async def _default_metadata(form_id: str):
    """默认元数据：走 kingdee_mcp.server._query_metadata。"""
    import kingdee_mcp.server as srv
    return await srv._query_metadata(form_id)


# ─────────────────────────────────────────────
# 辅助：解析 ExecuteBillQuery 返回的「行/列」
# ─────────────────────────────────────────────
def _first_cell(rows: object, col: int) -> object:
    """从 ExecuteBillQuery 结果（list[list] 或 list[dict]）取第一行第 col 列。"""
    if isinstance(rows, list) and rows:
        row = rows[0]
        if isinstance(row, (list, tuple)) and len(row) > col:
            return row[col]
        if isinstance(row, dict):
            # 字典形态下按 FieldKeys 顺序不可靠，调用方应明确用列序；此处尽力而为
            vals = [v for v in row.values() if v not in (None, "")]
            return vals[col] if len(vals) > col else None
    return None


def _parse_flex_map(meta: object) -> Dict[str, str]:
    """从 BD_ItemDetail 元数据解析 FFLEXx → 规范维度类型。

    返回 {"Flex4": "supplier", "Flex1": "department", ...}（索引为字符串键）。
    解析不到任何维度则返回空 dict。
    """
    out: Dict[str, str] = {}
    if not isinstance(meta, dict):
        return out
    nrd = meta.get("Result", {}).get("NeedReturnData")
    if not isinstance(nrd, dict):
        return out
    for ent in nrd.get("Entrys", []) or []:
        if not isinstance(ent, dict):
            continue
        for f in ent.get("Fields", []) or []:
            if not isinstance(f, dict):
                continue
            key = f.get("Key", "")
            m = re.match(r"^FFLEX(\d+)$", str(key))
            if not m:
                continue
            lookup = f.get("LookUpObjectFormId")
            dim = FORM_TO_DIM_TYPE.get(lookup) if lookup else None
            if dim:
                out["Flex" + m.group(1)] = dim
    return out


# ─────────────────────────────────────────────
# 核心：DimensionResolver
# ─────────────────────────────────────────────
class DimensionResolver:
    """把「业务维度语义」解析为金蝶 FDetailID 所需的两件事：

    1. 该科目需要哪些维度、分别落在哪个 Flex 位（get_account_flex_map）。
    2. 某个维度值（业务名/编码）对应的基础资料 FID（resolve_dimension_value）。

    支持注入 ``query_fn`` / ``metadata_fn``，便于单元测试脱离真机。
    """

    def __init__(
        self,
        query_fn: Optional[Callable[..., Awaitable[object]]] = None,
        metadata_fn: Optional[Callable[..., Awaitable[object]]] = None,
    ):
        self._query = query_fn or _default_query
        self._metadata = metadata_fn or _default_metadata
        self._flex_cache: Dict[str, Optional[Dict[str, str]]] = {}
        self._value_cache: Dict[tuple, int] = {}

    # —— 路径 1：科目 → Flex 映射 ————————————————————————————
    async def get_account_flex_map(self, account: str, org: Optional[str] = None) -> Optional[Dict[str, str]]:
        """返回该科目的 {FlexN: 维度类型}。

        - ``{}``  → 该科目是自由科目，无维度要求。
        - ``None`` → 元数据不可用，调用方应走 ``FLEX_NAME_TO_INDEX`` 降级。
        - 非空 dict → 动态解析成功。
        """
        if account in self._flex_cache:
            return self._flex_cache[account]
        try:
            acc = await self._query(
                "BD_Account", "FNumber,FItemDetailID",
                f"FNumber='{account}'", limit=1,
            )
            idv = _first_cell(acc, 1)  # FItemDetailID 在第 2 列
            if not idv:
                self._flex_cache[account] = {}
                return {}
            meta = await self._metadata("BD_ItemDetail")
            flex = _parse_flex_map(meta)
            if not flex:
                # 有维度方案但解析不到 Flex → 视为不可用，触发降级
                self._flex_cache[account] = None
                return None
            self._flex_cache[account] = flex
            return flex
        except Exception:
            self._flex_cache[account] = None
            return None

    # —— 路径 2：维度值 → FID ————————————————————————————————
    async def resolve_dimension_value(self, dim_type: str, value_hint: Union[str, int],
                                      org: Optional[str] = None) -> int:
        """把维度值提示（业务名 / 编码 / 已是 FID 的 int）解析为 FID。"""
        canon = _canon_dim_type(dim_type)
        if canon is None:
            raise ValueError(f"未知维度类型: {dim_type!r}")
        form = DIM_TYPE_TO_FORM[canon]
        cache_key = (form, org, str(value_hint))
        if cache_key in self._value_cache:
            return self._value_cache[cache_key]

        fid: object = None
        if isinstance(value_hint, bool):
            pass
        elif isinstance(value_hint, int):
            fid = value_hint
        else:
            s = str(value_hint).strip()
            if s.lstrip("-").isdigit():
                fid = int(s)
            else:
                org_filter = f" and FUseOrgId.FNumber='{org}'" if org else ""
                res = await self._query(
                    form, "FID,FNumber,FName",
                    f"FNumber='{s}'{org_filter}", limit=1,
                )
                fid = _first_cell(res, 0)
                if fid is None:
                    res2 = await self._query(
                        form, "FID,FNumber,FName",
                        f"FName='{s}'{org_filter}", limit=1,
                    )
                    fid = _first_cell(res2, 0)

        if fid is None:
            raise ValueError(
                f"在 {form}(组织{org or '?'}) 未找到维度值: {canon}={value_hint!r}"
            )
        fid = int(fid)
        self._value_cache[cache_key] = fid
        return fid


# ─────────────────────────────────────────────
# 通用维度解析（业务语义 → 金蝶 FDetailID 最小 flex 对象）
# ─────────────────────────────────────────────
def _to_id(v: Union[str, int]) -> int:
    """把维度值提示转成 int FID；已为 int 直接用，数字字符串也接受。"""
    if isinstance(v, bool):
        raise ValueError(f"维度值不能是布尔: {v!r}")
    if isinstance(v, int):
        return v
    s = str(v).strip()
    if not s.lstrip("-").isdigit():
        raise ValueError(f"维度值 {v!r} 不是合法 FID（应传业务名/编码由 MCP 解析，或传整数 FID）")
    return int(s)


async def materialize_fdetail(
    account: str,
    dimensions: Dict[str, Union[str, int]],
    org: Optional[str],
    resolver: "DimensionResolver",
) -> Optional[dict]:
    """把单条分录的「业务维度」解析成金蝶 FDetailID 最小 flex 对象。

    解析优先级：
    1. 维度键已是 FlexN（如 ``{"Flex4": 123}``）→ 直接用，值原样转 FID。
    2. 维度键是维度类型（如 ``supplier``）：
       a. 动态映射成功 → 用该科目真实的 Flex 位；
       b. 动态映射不可用（None）→ 降级到 FLEX_NAME_TO_INDEX 速查表并告警；
       c. 解析不出 Flex 位 → 抛清晰错误（科目不需要该维度 / 未知维度）。
    维度值：业务名/编码 → 查基础资料取 FID；已是 int → 原样使用。

    返回形态严格为 ``{"FlexN": {"Id": fid}}``，不带组合 Id 或 ``*_Id`` / ``OPCODE`` 兄弟键。
    空 dict（自由科目）→ 返回 ``None``（调用方据此决定不输出 FDetailID）。

    这是把原 voucher._materialize_one 的通用逻辑抽到维度层的结果，便于所有 Builder 复用。
    """
    if not dimensions:
        return None

    flex_map = await resolver.get_account_flex_map(account, org)  # {} / None / dict
    out: Dict[str, dict] = {}

    for raw_name, val in dimensions.items():
        name = str(raw_name)
        if name.startswith("Flex"):
            # 已是 Flex 位，跳过动态解析
            out[name] = {"Id": _to_id(val)}
            continue

        canon = _canon_dim_type(name)

        flex_key: Optional[str] = None
        if flex_map:  # 动态解析成功：在真实 Flex 映射里找该维度类型
            target = canon or name
            for fk, dt in flex_map.items():
                if dt == target:
                    flex_key = fk
                    break
            if flex_key is None:
                raise ValueError(
                    f"科目 {account} 的维度方案不含 {name!r}（其维度为 {flex_map}），"
                    f"请勿为该科目传此维度"
                )
        else:  # 降级：用硬编码速查表（有损，但至少能生成合法 FDetailID）
            flex_key = FLEX_NAME_TO_INDEX.get(name)
            if flex_key is None:
                raise ValueError(
                    f"无法识别维度 {name!r}（动态元数据不可用且不在速查表，"
                    f"请改用 FlexN 直写或补充映射）"
                )
            warnings.warn(
                f"[维度降级] 科目 {account} 的 '{name}' 无法动态定位 Flex 位，"
                f"已用速查表 {flex_key}（可能与该账套实际方案不符）",
                stacklevel=2,
            )

        # 解析维度值 → FID
        fid = await resolver.resolve_dimension_value(name, val, org)
        out[flex_key] = {"Id": int(fid)}

    return out or None
