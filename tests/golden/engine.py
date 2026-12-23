# -*- coding: utf-8 -*-
"""
参考记账引擎（纯 Python，与 K3 无关）—— 黄金测试数据集的「标准答案」来源。

职责：
    1. 载入 company.py 的期初余额 + 8 笔业务事件。
    2. 由业务事件推导每张凭证（业务语义 → 科目/借贷/金额）。
    3. 独立算出预期：总账余额、利润表、资产负债表，并做内部勾稽自检。
    4. 把凭证映射成 K3 需要的 FNumber 形态，供 run_golden.py 真机写入与比对。

本引擎不连接 K3，因此它的结果是「业务正确性」的独立裁判；
K3 真实报表必须与之逐项一致，才算 MCP 业务逻辑正确。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Tuple

from company import DR, CR, ACCOUNT_MAP, INITIAL, EVENTS


# 科目类别：用于构建资产负债表（资产/负债/权益/损益）。
ACCOUNT_TYPE = {
    "库存现金": "asset", "银行存款": "asset", "应收账款": "asset",
    "原材料": "asset", "库存商品": "asset", "固定资产": "asset",
    "累计折旧": "contra_asset",  # 贷方余额（备抵）
    "应付账款": "liability", "应付职工薪酬": "liability",
    "应交税费": "liability", "应交税费-进项税额": "liability", "应交税费-销项税额": "liability",
    "实收资本": "equity", "未分配利润": "equity",
    "主营业务收入": "income", "主营业务成本": "expense", "管理费用": "expense",
}


@dataclass
class VoucherSpec:
    """一张推导出的凭证（业务语义层，不含任何 K3 内部字段名）。"""
    vid: int
    date: str
    desc: str
    entries: List[Tuple[str, str, float, str]]  # (业务科目, DR/CR, 金额, 摘要)


@dataclass
class GoldenResult:
    initial_total: float = 0.0
    vouchers: List[VoucherSpec] = field(default_factory=list)
    gl_balances: Dict[str, Tuple[float, float]] = field(default_factory=dict)  # 科目 -> (借, 贷)
    profit: Dict[str, float] = field(default_factory=dict)
    balance_sheet: Dict[str, float] = field(default_factory=dict)
    checks: Dict[str, bool] = field(default_factory=dict)


def _round(x: float) -> float:
    return round(float(x), 2)


def build_vouchers() -> List[VoucherSpec]:
    """业务事件 → 推导凭证列表。"""
    out: List[VoucherSpec] = []
    for ev in EVENTS:
        out.append(VoucherSpec(
            vid=ev["id"], date=ev["date"], desc=ev["desc"], entries=list(ev["entries"])
        ))
    return out


def _initial_balances() -> Dict[str, Tuple[float, float]]:
    bal: Dict[str, Tuple[float, float]] = {acc: [0.0, 0.0] for acc, _, _ in INITIAL}
    for acc, side, amt in INITIAL:
        if side == DR:
            bal[acc][0] += amt
        else:
            bal[acc][1] += amt
    # 转成 tuple
    return {k: (v[0], v[1]) for k, v in bal.items()}


def compute() -> GoldenResult:
    """推导全部凭证并计算预期总账/利润表/资产负债表 + 内部勾稽自检。"""
    res = GoldenResult()
    bal = _initial_balances()
    res.gl_balances = bal

    # 期初平衡检查
    init_dr = sum(v[0] for v in bal.values())
    init_cr = sum(v[1] for v in bal.values())
    res.initial_total = init_dr

    vouchers = build_vouchers()
    res.vouchers = vouchers

    # 逐张凭证：检查借贷平衡，并累加到总账
    voucher_ok = True
    for v in vouchers:
        vdr = sum(a for _, side, a, _ in v.entries if side == DR)
        vcr = sum(a for _, side, a, _ in v.entries if side == CR)
        if _round(vdr) != _round(vcr):
            voucher_ok = False
        for acc, side, amt, _ in v.entries:
            d, c = bal.get(acc, (0.0, 0.0))
            if side == DR:
                d += amt
            else:
                c += amt
            bal[acc] = (d, c)
    res.gl_balances = bal

    # 利润表
    revenue = bal["主营业务收入"][1]          # 贷方发生额
    cogs = bal["主营业务成本"][0]            # 借方发生额
    mgmt = bal["管理费用"][0]                # 借方发生额
    profit = _round(revenue - cogs - mgmt)
    res.profit = {
        "主营业务收入": _round(revenue),
        "主营业务成本": _round(cogs),
        "管理费用": _round(mgmt),
        "利润总额": profit,
    }

    # 资产负债表（损益类科目期末清零、结转至未分配利润）
    assets = 0.0
    contra = 0.0
    liabilities = 0.0
    equity = 0.0
    for acc, (d, c) in bal.items():
        atype = ACCOUNT_TYPE.get(acc, "unknown")
        if atype == "asset":
            assets += _round(d - c)          # 资产通常为借余
        elif atype == "contra_asset":
            contra += _round(c - d)          # 备抵为贷余，抵减资产
        elif atype == "liability":
            liabilities += _round(c - d)     # 负债为贷余
        elif atype == "equity":
            equity += _round(c - d)          # 权益为贷余（含未分配利润期初）
    # 损益结转：利润并入未分配利润
    equity_with_profit = _round(equity + profit)
    assets_net = _round(assets - contra)
    liab_equity = _round(liabilities + equity_with_profit)

    res.balance_sheet = {
        "资产总计": assets_net,
        "负债合计": _round(liabilities),
        "权益合计(含利润)": equity_with_profit,
        "负债及权益总计": liab_equity,
        "利润总额": profit,
    }
    res.checks = {
        "期初借贷平衡": _round(init_dr) == _round(init_cr),
        "每张凭证借贷平衡": voucher_ok,
        "资产负债表平衡": _round(assets_net) == _round(liab_equity),
    }
    return res


def to_k3_entries(v: VoucherSpec, account_map: Dict[str, str] = ACCOUNT_MAP):
    """把一张业务凭证映射成 K3 VoucherEntry 输入（account=FNumber）。"""
    from kingdee_mcp.builders.voucher import VoucherEntry
    out = []
    for acc, side, amt, expl in v.entries:
        fnum = account_map.get(acc)
        if not fnum:
            raise KeyError(f"科目无 K3 映射: {acc}")
        out.append(VoucherEntry(
            account=fnum,
            explanation=expl,
            debit=amt if side == DR else 0.0,
            credit=amt if side == CR else 0.0,
        ))
    return out


if __name__ == "__main__":
    r = compute()
    print("=== 期初总额(借=贷) ===", r.initial_total, "checks:", r.checks.get("期初借贷平衡"))
    print("\n=== 利润表 ===")
    for k, v in r.profit.items():
        print(f"  {k}: {v:,.2f}")
    print("\n=== 资产负债表 ===")
    for k, v in r.balance_sheet.items():
        print(f"  {k}: {v:,.2f}")
    print("\n=== 内部勾稽自检 ===")
    for k, v in r.checks.items():
        print(f"  [{'OK' if v else 'FAIL'}] {k}")
    print("\n=== 推导凭证数 ===", len(r.vouchers))
