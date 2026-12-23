"""DimensionResolver / materialize_dimensions 单元测试。

全程 mock 注入 query_fn / metadata_fn，**不依赖真机**：
- 验证「科目 → FITEMDETAILID → 元数据 Flex 映射」主路径
- 验证元数据不可用时的降级路径（FLEX_NAME_TO_INDEX 速查表）
- 验证维度值解析（int / 数字串 / 业务名查基础资料 / 未找到报错）
- 验证 materialize 把业务语义 {"supplier":"供应商A"} 变成 {"Flex4":{"Id":FID}}
"""
import sys
sys.path.insert(0, "src")

import pytest

from kingdee_mcp.builders.dimension import DimensionResolver, _parse_flex_map
from kingdee_mcp.builders.voucher import VoucherEntry, materialize_dimensions


# ── 模拟金蝶响应 ──────────────────────────────────────────────
BD_ITEMDETAIL_META = {
    "Result": {
        "NeedReturnData": {
            "Entrys": [
                {
                    "Key": "FBillHead",
                    "Fields": [
                        {"Key": "FFLEX1", "LookUpObjectFormId": "BD_Department"},
                        {"Key": "FFLEX4", "LookUpObjectFormId": "BD_Supplier"},
                        {"Key": "FFLEX10", "LookUpObjectFormId": "FA_ASSETTYPE"},
                        {"Key": "FName", "LookUpObjectFormId": None},
                    ],
                }
            ]
        }
    }
}


def _account_rows(itemdetail_id):
    # BD_Account 查询：col0=FNumber, col1=FItemDetailID
    return [["2202.01", itemdetail_id]]


def _supplier_rows(fid=999, number="VEN00001", name="供应商A"):
    # BD_Supplier 查询：col0=FID, col1=FNumber, col2=FName
    return [[fid, number, name]]


def _make_query(account_idv, supplier_rows, *, other=None):
    async def _q(form_id, field_keys, filter_string, limit=1):
        if form_id == "BD_Account":
            return _account_rows(account_idv)
        if form_id == "BD_Supplier":
            return supplier_rows
        return other or []
    return _q


async def _meta_ok(form_id):
    return BD_ITEMDETAIL_META


async def _meta_none(form_id):
    return None


# ── 元数据解析单测 ────────────────────────────────────────────
def test_parse_flex_map():
    m = _parse_flex_map(BD_ITEMDETAIL_META)
    assert m == {"Flex1": "department", "Flex4": "supplier", "Flex10": "asset_category"}


def test_parse_flex_map_empty():
    assert _parse_flex_map(None) == {}
    assert _parse_flex_map({"Result": {}}) == {}


# ── 路径1：科目 → Flex 映射 ───────────────────────────────────
async def test_flex_map_dynamic():
    r = DimensionResolver(query_fn=_make_query(105210, _supplier_rows()),
                          metadata_fn=_meta_ok)
    m = await r.get_account_flex_map("2202.01", "100")
    assert m == {"Flex1": "department", "Flex4": "supplier", "Flex10": "asset_category"}


async def test_flex_map_free_account():
    r = DimensionResolver(query_fn=_make_query(None, _supplier_rows()),
                          metadata_fn=_meta_ok)
    assert await r.get_account_flex_map("1001", "100") == {}


async def test_flex_map_metadata_unavailable():
    r = DimensionResolver(query_fn=_make_query(105210, _supplier_rows()),
                          metadata_fn=_meta_none)
    assert await r.get_account_flex_map("2202.01", "100") is None


# ── 路径2：维度值 → FID ──────────────────────────────────────
async def test_resolve_value_int():
    r = DimensionResolver(query_fn=_make_query(None, _supplier_rows()))
    assert await r.resolve_dimension_value("supplier", 123, "100") == 123


async def test_resolve_value_number_string():
    r = DimensionResolver(query_fn=_make_query(None, _supplier_rows()))
    assert await r.resolve_dimension_value("supplier", "777", "100") == 777


async def test_resolve_value_by_name():
    r = DimensionResolver(query_fn=_make_query(None, _supplier_rows(fid=999)))
    assert await r.resolve_dimension_value("supplier", "供应商A", "100") == 999


async def test_resolve_value_not_found():
    r = DimensionResolver(query_fn=_make_query(None, []))
    with pytest.raises(ValueError):
        await r.resolve_dimension_value("supplier", "不存在的供应商", "100")


async def test_resolve_value_unknown_type():
    r = DimensionResolver(query_fn=_make_query(None, []))
    with pytest.raises(ValueError):
        await r.resolve_dimension_value("frobnicate", "x", "100")


# ── materialize 集成 ─────────────────────────────────────────
async def test_materialize_supplier_name():
    r = DimensionResolver(query_fn=_make_query(105210, _supplier_rows(fid=999)),
                          metadata_fn=_meta_ok)
    entries = [VoucherEntry(account="2202.01", credit=10000.0,
                            dimensions={"supplier": "供应商A"})]
    fd = await materialize_dimensions(entries, "100", resolver=r)
    assert fd == [{"Flex4": {"Id": 999}}]


async def test_materialize_raw_flex():
    r = DimensionResolver(query_fn=_make_query(105210, _supplier_rows()))
    entries = [VoucherEntry(account="2202.01", credit=10000.0,
                            dimensions={"Flex4": 123})]
    fd = await materialize_dimensions(entries, "100", resolver=r)
    assert fd == [{"Flex4": {"Id": 123}}]


async def test_materialize_dim_not_in_account():
    r = DimensionResolver(query_fn=_make_query(105210, _supplier_rows()),
                          metadata_fn=_meta_ok)
    entries = [VoucherEntry(account="2202.01", credit=10000.0,
                            dimensions={"customer": "某客户"})]
    with pytest.raises(ValueError):
        await materialize_dimensions(entries, "100", resolver=r)


async def test_materialize_fallback_when_metadata_unavailable():
    # 元数据不可用 → 降级到 FLEX_NAME_TO_INDEX（supplier→Flex4）
    r = DimensionResolver(query_fn=_make_query(105210, _supplier_rows(fid=888)),
                          metadata_fn=_meta_none)
    entries = [VoucherEntry(account="2202.01", credit=10000.0,
                            dimensions={"supplier": "供应商A"})]
    fd = await materialize_dimensions(entries, "100", resolver=r)
    assert fd == [{"Flex4": {"Id": 888}}]


async def test_materialize_unknown_dim_fallback_fails():
    r = DimensionResolver(query_fn=_make_query(105210, _supplier_rows()),
                          metadata_fn=_meta_none)
    entries = [VoucherEntry(account="2202.01", credit=10000.0,
                            dimensions={"zzz": 1})]
    with pytest.raises(ValueError):
        await materialize_dimensions(entries, "100", resolver=r)


async def test_materialize_free_account_no_dimensions():
    r = DimensionResolver(query_fn=_make_query(None, _supplier_rows()),
                          metadata_fn=_meta_ok)
    entries = [VoucherEntry(account="1001", debit=100.0)]
    fd = await materialize_dimensions(entries, "100", resolver=r)
    assert fd == [None]
