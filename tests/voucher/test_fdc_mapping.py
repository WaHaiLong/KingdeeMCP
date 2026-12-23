"""字段映射回归：方向字段 ``FDC`` 必须是字符串 "1"（借）/ "-1"（贷）。

view 返回的是 ``DC``，且可能是整数；Save 要求 ``FDC`` 为字符串方向，类型写错整条分录无效。
"""
import sys
sys.path.insert(0, "src")

from kingdee_mcp.builders.voucher import VoucherEntry, build_voucher_model


def _pair():
    return [
        VoucherEntry(account="1601", explanation="借", debit=100.0, dimensions={"资产类别": 3}),
        VoucherEntry(account="1601", explanation="贷", credit=100.0, dimensions={"资产类别": 3}),
    ]


def test_fdc_debit_is_string_one():
    model = build_voucher_model(entries=_pair(), doc_date="2020-02-28")
    assert model["FEntity"][0]["FDC"] == "1"
    assert isinstance(model["FEntity"][0]["FDC"], str)


def test_fdc_credit_is_string_minus_one():
    model = build_voucher_model(entries=_pair(), doc_date="2020-02-28")
    assert model["FEntity"][1]["FDC"] == "-1"
    assert isinstance(model["FEntity"][1]["FDC"], str)


def test_fdc_absent_propertyname_dc():
    model = build_voucher_model(entries=_pair(), doc_date="2020-02-28")
    for row in model["FEntity"]:
        assert "DC" not in row, "DC 是查询字段名，写入必须用 FDC 字符串"
