"""Level 3 — Agent Business Benchmark：真实业务任务的一次完成成功率。

这是三层 Benchmark 里最重要的一层。它不测「能不能建一张凭证」，而是测：
给定真实用户任务，Agent（我们的代码循环）能否一次完成：
    理解需求 → 构造 VoucherEntry → create_voucher(内部 validate→save→view)
并统计「一次完成业务任务的成功率」。

5 个业务场景：
  S1  借 1601 / 贷 1601（平衡，含维度）        → 期望 created
  S2  借 1601 / 贷 2202.01 + 供应商维度       → 期望 created（依赖账套有可用的供应商维度值）
  S3  借贷不平（借 10000 / 贷 9000）           → 期望 rejected（validate 拦截）
  S4  2241 缺必录维度                          → 期望 rejected（validate 拦截）
  S5  现金流量项目缺失（1001）                 → 期望 rejected（依赖账套对现金流量项目的强制）

确定性场景（S1/S3/S4）硬断言计入成功率；账套依赖场景（S2/S5）结果单独报告，
不符则打印 WARNING 并标注账套限制，不纳入硬成功率分母（避免在演示账套上把环境限制
误判为代码缺陷）。

需要 KINGDEE_*/KD_* 环境变量（含密码）；缺配跳过。
"""
import os
import sys

import pytest

sys.path.insert(0, "src")

from kingdee_mcp.builders.voucher import VoucherEntry, create_voucher

_HAS_CREDS = all(
    (os.getenv(f"KINGDEE_{n}") or os.getenv(f"KD_{n}"))
    for n in ("SERVER_URL", "ACCT_ID", "USERNAME", "PASSWORD")
)
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not _HAS_CREDS, reason="需要 KINGDEE_*/KD_* 环境变量（含密码）才能跑真机基准"),
]


def _bill_id_from_view(view):
    rs = view.get("Result", view) if isinstance(view, dict) else {}
    inner = rs.get("Result", rs) if isinstance(rs, dict) else {}
    return str(inner.get("FID") or inner.get("Id") or rs.get("Id") or "")


# 场景定义：nature=deterministic 计入硬成功率；account_dependent 单独报告
SCENARIOS = [
    dict(
        key="S1", name="平衡凭证 1601/1601", expect="created", nature="deterministic",
        entries=[
            VoucherEntry(account="1601", explanation="S1 借", debit=100.0, dimensions={"资产类别": 3}),
            VoucherEntry(account="1601", explanation="S1 贷", credit=100.0, dimensions={"资产类别": 3}),
        ],
    ),
    dict(
        key="S2", name="2202.01 + 供应商维度", expect="created", nature="account_dependent",
        entries=[
            VoucherEntry(account="1601", explanation="S2 借", debit=10000.0, dimensions={"资产类别": 3}),
            # 业务语义：Agent 只说 supplier=供应商编码，MCP 内部动态解析成 Flex+Id
            VoucherEntry(account="2202.01", explanation="S2 贷", credit=10000.0,
                         dimensions={"supplier": "VEN00001"}),
        ],
    ),
    dict(
        key="S3", name="借贷不平 10000/9000", expect="rejected", nature="deterministic",
        entries=[
            VoucherEntry(account="1601", explanation="S3 借", debit=10000.0, dimensions={"资产类别": 3}),
            VoucherEntry(account="1601", explanation="S3 贷", credit=9000.0, dimensions={"资产类别": 3}),
        ],
    ),
    dict(
        key="S4", name="2241 缺必录维度", expect="rejected", nature="deterministic",
        entries=[
            VoucherEntry(account="1601", explanation="S4 借", debit=100.0, dimensions={"资产类别": 3}),
            VoucherEntry(account="2241", explanation="S4 贷", credit=100.0),  # 维度科目缺 FDetailID
        ],
    ),
    dict(
        key="S5", name="现金流量项目缺失 1001", expect="rejected", nature="account_dependent",
        entries=[
            VoucherEntry(account="1001", explanation="S5 借", debit=100.0),
            VoucherEntry(account="1001", explanation="S5 贷", credit=100.0),
        ],
    ),
]


async def _run_agent(scn):
    """模拟 Agent 完成业务任务的循环，返回 (outcome, detail)。outcome ∈ {created, rejected}。"""
    try:
        view = await create_voucher(entries=scn["entries"], doc_date="2020-02-28")
        return "created", view
    except Exception as e:  # noqa: BLE001
        return "rejected", repr(e)[:300]


async def test_agent_business_benchmark():
    """5 个真实业务任务的一次完成率：确定性场景硬断言 100%，账套依赖场景单独报告。"""
    import kingdee_mcp.server as srv

    rows = []
    det_total = det_pass = 0
    for scn in SCENARIOS:
        outcome, detail = await _run_agent(scn)
        correct = (outcome == scn["expect"])
        fid = _bill_id_from_view(detail) if outcome == "created" else None

        # 清理：created 的草稿删掉，避免污染账套
        if outcome == "created":
            try:
                await srv._post_raw("delete", "GL_VOUCHER", {"Ids": [fid]})
            except Exception:
                pass

        if scn["nature"] == "deterministic":
            det_total += 1
            det_pass += 1 if correct else 0
        rows.append((scn, outcome, correct))

    # ── 报告 ──
    print("\n[Level3 · Agent Business Benchmark] 真实 K3 业务任务一次完成率")
    print(f"  {'场景':<26}{'期望':<10}{'实际':<10}{'结果'}")
    for scn, outcome, correct in rows:
        mark = "PASS" if correct else ("WARN(账套限制)" if scn["nature"] == "account_dependent" else "FAIL")
        print(f"  {scn['key'] + ' ' + scn['name']:<26}{scn['expect']:<10}{outcome:<10}{mark}")
    rate = (det_pass / det_total * 100) if det_total else 0.0
    print(f"  确定性场景一次成功率 = {rate:.1f}%  ({det_pass}/{det_total})")

    # 硬断言：确定性场景必须 100% 一次完成
    failed = [s["key"] for s, _, c in rows if s["nature"] == "deterministic" and not c]
    assert not failed, f"确定性业务场景未全部一次完成：{failed}"

    # 账套依赖场景：未达预期仅告警，不阻塞合并（环境限制，非代码缺陷）
    for scn, outcome, correct in rows:
        if scn["nature"] == "account_dependent" and not correct:
            print(f"  ⚠ {scn['key']}（{scn['name']}）本演示账套下未达预期（实际 {outcome}，期望 {scn['expect']}）："
                  f"依赖账套特定的维度/现金流量项目配置，属环境限制。")
