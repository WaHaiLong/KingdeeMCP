"""字段映射回归：贷方金额必须用元数据 Key ``FCREDIT``，而非查询返回的 ``CREDIT``。"""
import sys
sys.path.insert(0, "src")

from kingdee_mcp.builders.voucher import VoucherEntry, build_voucher_model


def _pair():
    return [
        VoucherEntry(account="1601", explanation="借", debit=100.0, dimensions={"资产类别": 3}),
        VoucherEntry(account="1601", explanation="贷", credit=100.0, dimensions={"资产类别": 3}),
    ]


def test_credit_uses_fkey_not_propertyname():
    model = build_voucher_model(entries=_pair(), doc_date="2020-02-28")
    row = model["FEntity"][1]   # 贷方行
    assert "FCREDIT" in row, "Save 模型必须含 FCREDIT"
    assert row["FCREDIT"] == 100.0
    assert "CREDIT" not in row, "CREDIT 是查询字段名，写入必须用 FCREDIT"
