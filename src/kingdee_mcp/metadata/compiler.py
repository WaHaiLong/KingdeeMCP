"""Metadata Compiler —— 从真实 K3 元数据自动生成 BusinessSchema（层级 ②）。

设计要点：
- 不重新发明元数据获取：复用 ``kingdee_get_fields``（内部调 QueryBusinessInfo，带缓存）。
- 通过 ``metadata_provider`` 注入，便于单测用假数据、生产用真 K3。
- 元数据给得了的（字段/必填/分录 Key/lookup/caption）全自动；
  元数据给不了的（业务量字段是否必填、条件规则、默认值）用启发式标记 +
  human_supplement 留口，绝不替人工下结论。
"""

from __future__ import annotations

import json
import re
from typing import Any, Awaitable, Callable, Optional

from .schema import BusinessSchema, EntrySchema, FieldSchema, _slug

# 命名启发式（保守）：仅精确命中用户点名的「业务必填但元数据未标」字段，
# 避免把几十个计算/财务字段全标成疑似必填而淹没 human_supplement。
# 更广的业务必填清单由人工在 BusinessSchema.human_supplement.defaults/rules 中补充。
_BIZ_EXACT = {"fqty", "fprice", "ftaxprice", "fentrytaxrate"}


async def compile(
    form_id: str,
    metadata_provider: Optional[Callable[[str, Optional[str]], Awaitable[str]]] = None,
) -> BusinessSchema:
    """把真实 K3 元数据编译成 BusinessSchema。

    Args:
        form_id: 表单 ID，如 PUR_PurchaseOrder / GL_VOUCHER。
        metadata_provider: ``(form_id, entry_key|None) -> JSON str``。
            默认走 ``kingdee_mcp.server.kingdee_get_fields``（真实 K3）。

    Returns:
        BusinessSchema：主表字段 + 各分录字段（含友好名/必填/lookup/caption）
        + human_supplement（待人工确认的业务必填、条件规则、默认值）。
    """
    if metadata_provider is None:
        from kingdee_mcp.server import FieldQueryInput, kingdee_get_fields

        async def _default(fid: str, ek: Optional[str]) -> str:
            kw: dict[str, Any] = {"form_id": fid, "verbose": True}
            if ek:
                kw["entry_key"] = ek
            return await kingdee_get_fields(FieldQueryInput(**kw))

        provider = _default
    else:
        provider = metadata_provider

    raw = await provider(form_id, None)
    data = json.loads(raw)
    md = data.get("metadata", {})

    schema = BusinessSchema(form_id=form_id)

    # 主表字段
    for f in md.get("main_fields", []):
        name = f.get("name", "")
        must = bool(f.get("must"))
        likely = (not must) and (name.lower() in _BIZ_EXACT)
        schema.fields.append(
            FieldSchema(
                business_key=_slug(name),
                kingdee_key=name,
                caption=f.get("caption", ""),
                required=must,
                lookup=f.get("lookup"),
                likely_business_required=likely,
            )
        )

    # 分录字段（逐实体钻取，拿 caption + 全字段）
    for ek, esum in (md.get("entries") or {}).items():
        raw_e = await provider(form_id, ek)
        de = json.loads(raw_e).get("entry", {})
        ent = EntrySchema(
            kingdee_key=ek,
            caption=de.get("caption", (esum or {}).get("caption", "")),
        )
        for c in de.get("fields", []):
            name = c.get("name", "")
            must = bool(c.get("must"))
            likely = (not must) and (name.lower() in _BIZ_EXACT)
            ent.fields.append(
                FieldSchema(
                    business_key=_slug(name),
                    kingdee_key=name,
                    caption=c.get("caption", ""),
                    required=must,
                    lookup=c.get("lookup"),
                    likely_business_required=likely,
                )
            )
        schema.entries.append(ent)

    # human_supplement：自动收集「疑似业务必填」，条件规则/默认值留空待人工补
    biz_req: list[str] = [
        fs.business_key for fs in schema.fields if fs.likely_business_required
    ]
    for e in schema.entries:
        for fs in e.fields:
            if fs.likely_business_required:
                biz_req.append(f"{e.kingdee_key}.{fs.business_key}")
    schema.human_supplement = {
        "business_required_candidates": sorted(set(biz_req)),
        "conditional_rules": [],   # 人工补充：如「批号随物料批次控制」「供应商维度启用则带 FDetailID」
        "defaults": {},            # 人工补充：如 business_type=CG、tax_rate=13
        "note": (
            "likely_business_required 由命名启发式推断，需人工确认；"
            "条件必填与默认值需人工补充后存入 BusinessSchema，不参与自动推导。"
        ),
    }
    return schema
