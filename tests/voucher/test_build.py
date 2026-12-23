"""构造器整体回归：借贷平衡校验、表头字段、期间推导、金额/本位币字段。

这张"最小可用凭证"对应线上已验证的 #181 / #182（1601 + Flex10:3 同构），
任何把以前能工作的凭证结构改坏的代码都会在这里 FAIL。
"""
import sys
sys.path.insert(0, "src")

from datetime import date
from kingdee_mcp.builders.voucher import VoucherEntry, build_voucher_model


def _minimal_pair():
    return [
        VoucherEntry(account="1601", explanation="借固定资产", debit=100.0,
                     dimensions={"资产类别": 3}),
        VoucherEntry(account="1601", explanation="贷固定资产", credit=100.0,
                     dimensions={"资产类别": 3}),
    ]


def test_balanced_ok():
    model = build_voucher_model(entries=_minimal_pair(), doc_date="2020-02-28")
    assert model["FDEBITTOTAL"] == 100.0
    assert model["FCREDITTOTAL"] == 100.0


def test_unbalanced_rejected():
    import pytest
    with pytest.raises(ValueError):
        build_voucher_model(
            entries=[
                VoucherEntry(account="1601", debit=100.0, dimensions={"资产类别": 3}),
                VoucherEntry(account="1601", credit=90.0, dimensions={"资产类别": 3}),
            ],
            doc_date="2020-02-28",
        )


def test_both_debit_credit_rejected():
    import pytest
    with pytest.raises(ValueError):
        build_voucher_model(
            entries=[VoucherEntry(account="1601", debit=100.0, credit=50.0,
                                  dimensions={"资产类别": 3})],
            doc_date="2020-02-28",
        )


def test_head_fields_use_fkey():
    model = build_voucher_model(entries=_minimal_pair(), doc_date="2020-02-28")
    assert model["FAccountBookID"] == {"FNumber": "001"}
    assert model["FACCBOOKORGID"] == {"FNumber": "100"}
    assert model["FVOUCHERGROUPID"] == {"FNumber": "PRE001"}
    assert model["FDocumentStatus"] == "Z"
    assert model["FDate"] == "2020-02-28T00:00:00"
    assert model["FYEAR"] == 2020
    assert model["FPERIOD"] == 2            # 由 2020-02-28 推导
    assert model["FEntity"][0]["FEXCHANGERATETYPE"] == {"FNumber": "HLTX01_SYS"}


def test_period_derivation_from_date_object():
    model = build_voucher_model(entries=_minimal_pair(), doc_date=date(2020, 2, 28))
    assert model["FYEAR"] == 2020
    assert model["FPERIOD"] == 2


def test_entry_has_amount_fields():
    model = build_voucher_model(entries=_minimal_pair(), doc_date="2020-02-28")
    r0 = model["FEntity"][0]
    assert r0["FAMOUNTFOR"] == 100.0        # 原币
    assert r0["FAmount"] == 100.0           # 本位币
    assert r0["FEXPLANATION"] == "借固定资产"
