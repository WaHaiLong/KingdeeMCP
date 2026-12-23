"""核算维度回归：FDetailID 必须是最小 flex 对象 ``{"FlexN": {"Id": fid}}``。

本次测试坑：带组合 Id / ``*_Id`` / ``OPCODE`` 兄弟键会让整条分录反序列化失败。
"""
import sys
sys.path.insert(0, "src")

from kingdee_mcp.builders.voucher import VoucherEntry, build_voucher_model, _resolve_detail_id


def test_friendly_name_maps_to_flex():
    # 友好名 "资产类别" → Flex10
    detail = _resolve_detail_id({"资产类别": 3})
    assert detail == {"Flex10": {"Id": 3}}


def test_raw_flex_key_passthrough():
    # 已给 FlexN 直接透传
    detail = _resolve_detail_id({"Flex4": 9})
    assert detail == {"Flex4": {"Id": 9}}


def test_multiple_dimensions():
    detail = _resolve_detail_id({"供应商": 9, "部门": 2})
    assert detail == {"Flex4": {"Id": 9}, "Flex1": {"Id": 2}}


def test_empty_dimensions_omits_fdetailid():
    # 自由科目（无维度）→ 不输出 FDetailID（借 2241，贷 1601 平衡）
    model = build_voucher_model(
        entries=[
            VoucherEntry(account="2241", explanation="无维度", debit=100.0),
            VoucherEntry(account="1601", explanation="平衡", credit=100.0,
                         dimensions={"资产类别": 3}),
        ],
        doc_date="2020-02-28",
    )
    assert "FDetailID" not in model["FEntity"][0]


def test_dimension_in_entry_payload():
    model = build_voucher_model(
        entries=[
            VoucherEntry(account="1601", explanation="借固定资产", debit=100.0,
                         dimensions={"资产类别": 3}),
            VoucherEntry(account="1601", explanation="贷固定资产", credit=100.0,
                         dimensions={"资产类别": 3}),
        ],
        doc_date="2020-02-28",
    )
    assert model["FEntity"][0]["FDetailID"] == {"Flex10": {"Id": 3}}
    # 不允许出现组合 Id / 兄弟键形态
    fid = model["FEntity"][0]["FDetailID"]
    assert set(fid.keys()) == {"Flex10"}
    assert set(fid["Flex10"].keys()) == {"Id"}


def test_unknown_dimension_key_rejected():
    import pytest
    with pytest.raises(ValueError):
        _resolve_detail_id({"未知维度": 1})
