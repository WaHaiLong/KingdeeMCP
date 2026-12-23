"""Business Schema —— ERP MCP 四层架构的第 ② 层。

层级划分（见 references/framework.md §8）：
  ① Metadata Discovery（kingdee_get_fields / QueryBusinessInfo）
        ↓ 回答「K3 有什么字段」
  ② Business Schema（本模块）
        ↓ 回答「这次业务需要填什么」——带友好名、标出需人工补的条件规则
  ③ Builder（BusinessBuilder.build_model）
        ↓ 回答「业务数据怎么变成 K3 Key」
  ④ Validate / Save / View（基类管线）

``BusinessSchema`` 把金蝶内部 Key（FSupplierId）映射成 Agent 友好的业务键
（supplier_id），同时保留 ``kingdee_key`` / ``caption`` / ``lookup`` 供真正写盘用。
元数据不会标「业务必填 / 条件必填」（如 FQty/FPrice），这些由 ``likely_business_required``
启发式标记，最终由 human_supplement 让人工确认。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional


def _slug(key: str) -> str:
    """金蝶 Key → 业务友好键。

    FSupplierId -> supplier_id；FPurchaseOrgId -> purchase_org_id；
    FMaterialId -> material_id；FQty -> qty；FEntrySettleOrgId -> entry_settle_org_id。
    兼容全大写 K3 字段名（如 FSTOCKBASEQTY -> stock_base_qty，不分拆成每字母）。
    """
    s = key[1:] if key.startswith("F") else key
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", s)
    s = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", s)
    return s.lower()


@dataclass
class FieldSchema:
    business_key: str          # Agent 用的友好名，如 supplier_id
    kingdee_key: str           # 金蝶 Save 字段，如 FSupplierId
    caption: str               # 中文名，如 供应商
    required: bool = False     # 元数据 must_input
    lookup: Optional[str] = None      # 关联基础资料，如 BD_MATERIAL / None
    likely_business_required: bool = False  # 命名启发式：业务必填但元数据未标
    note: str = ""

    def to_dict(self) -> dict:
        d: dict[str, Any] = {
            "business_key": self.business_key,
            "kingdee_key": self.kingdee_key,
            "caption": self.caption,
            "required": self.required,
        }
        if self.lookup:
            d["lookup"] = self.lookup
        if self.likely_business_required:
            d["likely_business_required"] = True
            d["note"] = "元数据未标必录，但属业务量字段，通常业务必填（需人工确认）"
        return d


@dataclass
class EntrySchema:
    kingdee_key: str           # 分录实体 Key，如 FPOOrderEntry
    caption: str
    fields: list[FieldSchema] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "kingdee_key": self.kingdee_key,
            "caption": self.caption,
            "fields": {f.business_key: f.to_dict() for f in self.fields},
        }


@dataclass
class BusinessSchema:
    form_id: str
    fields: list[FieldSchema] = field(default_factory=list)
    entries: list[EntrySchema] = field(default_factory=list)
    human_supplement: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "form_id": self.form_id,
            "fields": {f.business_key: f.to_dict() for f in self.fields},
            "entries": {e.kingdee_key: e.to_dict() for e in self.entries},
            "human_supplement": self.human_supplement,
        }

    def missing_for(self, provided: set[str]) -> list[str]:
        """给定已提供的业务键集合，返回仍缺的「必填 + 疑似业务必填」键。"""
        need: list[str] = []
        for f in self.fields:
            if (f.required or f.likely_business_required) and f.business_key not in provided:
                need.append(f.business_key)
        for e in self.entries:
            for f in e.fields:
                if (f.required or f.likely_business_required) and f.business_key not in provided:
                    need.append(f"{e.kingdee_key}.{f.business_key}")
        return need
