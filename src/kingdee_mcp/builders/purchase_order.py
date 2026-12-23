"""采购订单（PUR_PurchaseOrder）的 BusinessBuilder 实现 —— 框架第二个参考实现。

目的：证明 ``kingdee-business-mcp-builder`` Skill 的范式**跨单据可复用**，
而不只是「凭证专用」。本类只写业务语义（FORM_ID + build_model + business_checks
+ entry_dimensions），维度解析 / 校验 / 保存 / 反查 / L2 真机回归全部复用
``BusinessBuilder`` 基类。

业务输入（Agent 只描述业务，不接触金蝶内部字段名）：
    {
      "supplier": "VEN00001",          # 供应商 FNumber
      "purchase_org": "100",           # 采购组织 FNumber（默认 100）
      "date": "2026-08-14",            # 业务日期 YYYY-MM-DD
      "bill_type": "CGDD01_SYS",       # 单据类型 FNumber（默认标准采购订单）
      "entries": [                      # 至少一条分录
        {"material": "1.01.001.0001", "qty": 1, "price": 100,
         "unit": "Pcs", "tax_rate": 13}
      ],
      "purchase_dept": "D001",         # 可选：采购部门 FNumber
      "purchaser": "EMP001",           # 可选：采购员 FNumber
    }

注：采购订单分录通常**不带辅助维度（FDetailID）**，故 ``entry_dimensions`` 返回 ``None``，
基类动态维度解析被自然跳过。这与 GL_VOUCHER（分录必带 FDetailID）形成对照，
正好覆盖框架「有/无维度」两种单据形态。
"""
from __future__ import annotations

from typing import Dict, List, Optional

from kingdee_mcp.builders.base import BusinessBuilder


class PurchaseOrderBuilder(BusinessBuilder):
    """PUR_PurchaseOrder 的 BusinessBuilder 实现（框架第二个参考实现）。

    只写业务语义；校验/保存/反查/L2 回归全部复用 BusinessBuilder 基类。
    """

    FORM_ID = "PUR_PurchaseOrder"
    # 真机 ground truth：仓库 tests/e2e/test_full_workflow.py 的 po_model 用
    # "FPOOrderEntry" 作为 Save 分录实体 key（既不是 PropertyName 的 "POOrderEntry"，
    # 也不是直觉的 "FPurchaseOrderEntry"）。key 错会导致 K3 看不到分录行、
    # 当成空行 → 级联「必填项」误报。以真机通过的 e2e 为权威来源。
    ENTRY_KEY = "FPOOrderEntry"

    def build_model(self, biz: dict, fdetails: List[Optional[dict]]) -> dict:
        """业务语义 → 金蝶 Save 内部模型（元数据 Key）。

        ``fdetails`` 对采购订单恒为 ``[None, ...]``（无辅助维度），直接忽略。
        采用仓库 ``tests/e2e/test_full_workflow.py`` 已验证可落库的字段 + 财务补全
        （FBillTypeID / FTaxRate / FTaxPrice），与 ``BILL_TEMPLATES`` 骨架一致。

        真机 ground truth（PUR_PurchaseOrder 专属，凭证无）：
        - 分录实体 key 必须是 ``FPOOrderEntry``（非 PropertyName 的 ``POOrderEntry``，
          也非直觉的 ``FPurchaseOrderEntry``）；key 错 → K3 看不到分录 → 级联「必填项」误报。
        - 分录必填 ``FEntrySettleOrgId``（分录结算组织），默认取采购组织；缺则校验报
          ``missing_required: ['FEntrySettleOrgId']``。
        - 分录还需 ``FUnitID`` / ``FPriceUnitId`` / ``FStockUnitID`` 三个单位字段。
        - 顶层必填 ``FBusinessType``（值为 ``{"FNumber": "CG"}``）。
        """
        supplier = biz["supplier"]
        org = biz.get("purchase_org", "100")
        bill_date = biz["date"]
        bill_type = biz.get("bill_type", "CGDD01_SYS")

        head: Dict[str, object] = {
            "FDate": f"{bill_date}T00:00:00",
            "FBillTypeID": {"FNumber": bill_type},
            "FBusinessType": {"FNumber": biz.get("business_type", "CG")},
            "FPurchaseOrgId": {"FNumber": org},
            "FSupplierId": {"FNumber": supplier},
        }
        if biz.get("purchase_dept"):
            head["FPurchaseDeptId"] = {"FNumber": biz["purchase_dept"]}
        if biz.get("purchaser"):
            head["FPurchaserId"] = {"FNumber": biz["purchaser"]}

        entries: List[dict] = []
        for e in biz["entries"]:
            qty = float(e["qty"])
            price = float(e["price"])
            tax_rate = float(e.get("tax_rate", 13))
            tax_price = round(price * (1 + tax_rate / 100.0), 6)
            row: Dict[str, object] = {
                "FMaterialId": {"FNumber": e["material"]},
                # 真机校验要求：分录结算组织 FEntrySettleOrgId 必填（默认=采购组织）
                "FEntrySettleOrgId": {"FNumber": e.get("settle_org", org)},
                "FUnitID": {"FNumber": e.get("unit", "Pcs")},
                "FPriceUnitId": {"FNumber": e.get("price_unit", e.get("unit", "Pcs"))},
                "FStockUnitID": {"FNumber": e.get("stock_unit", e.get("unit", "Pcs"))},
                "FQty": qty,
                "FPrice": price,
                "FTaxRate": tax_rate,
                "FTaxPrice": tax_price,
            }
            entries.append(row)

        return {**head, self.ENTRY_KEY: entries}

    def business_checks(self, model: dict) -> None:
        """本地业务校验（K3 Validate 对某些单据宽松，必须自己兜底）。"""
        if not model.get("FSupplierId"):
            raise ValueError("采购订单缺少供应商 FSupplierId")
        if not model.get("FPurchaseOrgId"):
            raise ValueError("采购订单缺少采购组织 FPurchaseOrgId")
        if not model.get("FDate"):
            raise ValueError("采购订单缺少业务日期 FDate")

        entries = model.get(self.ENTRY_KEY) or []
        if not entries:
            raise ValueError("采购订单至少需一条分录")
        for i, e in enumerate(entries):
            if not e.get("FMaterialId"):
                raise ValueError(f"第 {i + 1} 行分录缺少物料 FMaterialId")
            qty = float(e.get("FQty", 0) or 0)
            if qty <= 0:
                raise ValueError(f"第 {i + 1} 行分录数量必须 > 0（实际 {qty}）")
            price = float(e.get("FPrice", -1) if e.get("FPrice") is not None else -1)
            if price < 0:
                raise ValueError(f"第 {i + 1} 行分录单价不能为负（实际 {price}）")

    def entry_dimensions(self, biz: dict) -> List[Optional[dict]]:
        """采购订单分录无辅助维度 → 返回与分录等长的 None 列表（基类跳过维度解析）。"""
        return [None] * len(biz.get("entries", []))


async def create_purchase_order(
    *,
    supplier: str,
    entries: List[dict],
    purchase_org: str = "100",
    date: str = None,
    bill_type: str = "CGDD01_SYS",
    purchase_dept: Optional[str] = None,
    purchaser: Optional[str] = None,
    verify: bool = True,
) -> dict:
    """端到端创建采购订单（委托 PurchaseOrderBuilder，公开签名稳定）。

    调用方只需给 supplier + entries，无需知道任何金蝶内部字段名。
    """
    if date is None:
        raise ValueError("create_purchase_order 必须提供 date")
    builder = PurchaseOrderBuilder()
    biz = dict(
        supplier=supplier, entries=entries, purchase_org=purchase_org,
        date=date, bill_type=bill_type,
        purchase_dept=purchase_dept, purchaser=purchaser,
    )
    return await builder.create(biz, org=purchase_org, validate=verify, verify=verify, clean=False)
