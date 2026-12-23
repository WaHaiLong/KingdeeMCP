"""字段映射回归：借方金额必须用元数据 Key ``FDEBIT``，而非查询返回的 PropertyName ``DEBIT``。

这是本次测试最大的坑：把 view 的 DEBIT 直接拿去 Save，K3 静默忽略 → 金额读不到 → "借贷不等"。
"""
import sys
sys.path.insert(0, "src")

from kingdee_mcp.builders.voucher import VoucherEntry, build_voucher_model


def _pair():
    """一张借贷平衡的凭证（1601 + 资产类别维度），用于隔离单字段断言。"""
    return [
        VoucherEntry(account="1601", explanation="借", debit=100.0, dimensions={"资产类别": 3}),
        VoucherEntry(account="1601", explanation="贷", credit=100.0, dimensions={"资产类别": 3}),
    ]


def test_debit_uses_fkey_not_propertyname():
    model = build_voucher_model(entries=_pair(), doc_date="2020-02-28")
    row = model["FEntity"][0]
    assert "FDEBIT" in row, "Save 模型必须含 FDEBIT"
    assert row["FDEBIT"] == 100.0
    # 关键：绝不能出现查询用的 PropertyName
    assert "DEBIT" not in row, "DEBIT 是查询字段名，写入必须用 FDEBIT，否则被金蝶忽略"
    assert row["FCREDIT"] == 0.0


def test_debit_zero_for_credit_entry():
    model = build_voucher_model(entries=_pair(), doc_date="2020-02-28")
    row = model["FEntity"][1]   # 贷方行
    assert row["FDEBIT"] == 0.0
    assert row["FCREDIT"] == 100.0
    assert "DEBIT" not in row and "CREDIT" not in row
