"""端到端回归：最小可用凭证（#181 / #182 形态：1601 + Flex10:3 同构）。

对应线上已落库的真实凭证。任何把"以前能工作"的凭证结构改坏的代码，
这里的 save 都会 FAIL，从而立刻被发现。

需要 KINGDEE_* 或 KD_* 环境变量（账号密码登录，含密码）；缺配时自动跳过。
本仓库 server._login 统一认 KINGDEE_*/KD_* 两套前缀，凭据可任一套提供。

测试会创建一张草稿（Z）凭证并随后删除，不会在账套里留下垃圾。
"""
import os
import pytest

import sys
sys.path.insert(0, "src")

from kingdee_mcp.builders.voucher import VoucherEntry, build_voucher_model, to_save_request

_HAS_CREDS = all(
    (os.getenv(f"KINGDEE_{n}") or os.getenv(f"KD_{n}"))
    for n in ("SERVER_URL", "ACCT_ID", "USERNAME", "PASSWORD")
)
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not _HAS_CREDS, reason="需要 KINGDEE_* 环境变量（含密码）才能跑真机回归"),
]


async def test_create_minimal_voucher_regression():
    """1601 借/贷 各 100，带资产类别维度，保存后反查借贷平衡且为草稿，最后删除。"""
    import kingdee_mcp.server as srv  # 延迟导入：无 mcp / 无凭据时该测试被 skip，不触发导入错误
    entries = [
        VoucherEntry(account="1601", explanation="回归测试-借固定资产", debit=100.0,
                     dimensions={"资产类别": 3}),
        VoucherEntry(account="1601", explanation="回归测试-贷固定资产", credit=100.0,
                     dimensions={"资产类别": 3}),
    ]
    model = build_voucher_model(entries=entries, doc_date="2020-02-28")

    # 保存
    sres = await srv._post_raw("save", "GL_VOUCHER", model)
    rs = sres.get("Result", sres)
    assert rs.get("ResponseStatus", {}).get("IsSuccess", False), f"保存失败: {rs}"
    bill_id = rs.get("Id")
    assert bill_id, f"保存成功但未返回 Id: {sres}"

    try:
        # 反查验证
        view = await srv._post_raw("view", "GL_VOUCHER", {"Id": bill_id})
        vrs = view.get("Result", view)
        assert vrs.get("ResponseStatus", {}).get("IsSuccess", False), f"反查失败: {vrs}"
        inner = vrs.get("Result", vrs)
        # 该演示账套 GL 参数可能为『保存即提交/审核』，新建凭证状态为 Z(暂存) 或 A(已提交) 均视为非终态、可删除
        assert inner.get("DocumentStatus") in ("Z", "A"), f"应为非终态 Z/A，实际 {inner.get('DocumentStatus')}"
        # 借贷平衡
        debit = float(inner.get("DEBITTOTAL") or inner.get("FDEBITTOTAL") or 0)
        credit = float(inner.get("FCREDITTOTAL") or 0)
        assert debit == credit == 100.0, f"借贷不平衡: 借 {debit} 贷 {credit}"
    finally:
        # 清理：删除草稿，不污染账套
        del_res = await srv._post_raw("delete", "GL_VOUCHER", {"Ids": [bill_id]})
        drs = del_res.get("Result", del_res)
        assert drs.get("ResponseStatus", {}).get("IsSuccess", False), f"删除失败: {drs}"
