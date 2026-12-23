"""Level 2 — MCP Tool Benchmark：端到端 kingdee_create_voucher 链路压测。

Level 1（test_benchmark.py）只测了「构造器多快」，证明的是：
    VoucherEntry → build_voucher_model → JSON
这只能说明本地构造高效，**不能**说明整条 MCP 链路（Agent→MCP→K3 Validate→Save→View）
很快、稳定、正确。

本文件补上「MCP 工具」这一层：
    params → builder → materialize 维度 → validate → save → view
在真实 K3 上跑 N 次，统计：
    成功率 / P50 / P95 / P99 / 超时数 / 错误率 / 错误类型分布

输入（#181 形态，确定可成功）：
    借 1601 10000（资产类别=3）
    贷 1601 10000（资产类别=3）

⚠️ 污染控制：每次创建成功后立即删除（create→verify(view 已在 create_voucher 内完成)→delete），
   护栏断言「删除张数 == 成功张数」，保证账套 0 残留。

需要 KINGDEE_*/KD_* 环境变量（含密码）；缺配跳过。
迭代次数可用环境变量 BENCH_ITER 覆盖（默认 100）。
"""
import asyncio
import os
import sys
import time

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

# 默认 100 次：10 次只能说明「这次能跑」，100 次才有一点稳定性统计意义
N = int(os.getenv("BENCH_ITER", "100"))


def _bill_id_from_view(view):
    rs = view.get("Result", view) if isinstance(view, dict) else {}
    inner = rs.get("Result", rs) if isinstance(rs, dict) else {}
    return str(inner.get("FID") or inner.get("Id") or rs.get("Id") or "")


def _classify_err(e: Exception) -> str:
    """把异常归类到 Timeout/Validate/Save/View/Other，用于错误类型分布统计。"""
    if isinstance(e, (TimeoutError, asyncio.TimeoutError)):
        return "Timeout"
    msg = repr(e).lower()
    if "timeout" in msg or "connecterror" in msg or "readerror" in msg:
        return "Timeout"
    if "validate" in msg:
        return "ValidateError"
    if "save" in msg:
        return "SaveError"
    if "view" in msg:
        return "ViewError"
    return "Other"


async def _one_iteration():
    entries = [
        VoucherEntry(account="1601", explanation="L2-bench 借", debit=10000.0,
                     dimensions={"资产类别": 3}),
        VoucherEntry(account="1601", explanation="L2-bench 贷", credit=10000.0,
                     dimensions={"资产类别": 3}),
    ]
    t0 = time.perf_counter()
    # create_voucher 内部已含 view 反查（验证），成功后返回完整 view
    view = await create_voucher(entries=entries, doc_date="2020-02-28")
    dt = time.perf_counter() - t0
    return dt, _bill_id_from_view(view)


def _percentile(sorted_vals, q):
    if not sorted_vals:
        return 0.0
    k = max(0, min(len(sorted_vals) - 1, int(round((q / 100) * (len(sorted_vals) - 1)))))
    return sorted_vals[k]


async def test_mcp_tool_benchmark():
    """端到端压测 create_voucher：统计成功率、延迟分位、错误类型分布，且账套 0 残留。"""
    import kingdee_mcp.server as srv

    lats: list = []
    ok = 0
    deleted = 0
    cleanup_fail = 0
    err_by_type: dict = {}

    for i in range(N):
        fid = None
        try:
            dt, fid = await _one_iteration()
            lats.append(dt)
            ok += 1
        except Exception as e:                       # noqa: BLE001
            err_by_type[_classify_err(e)] = err_by_type.get(_classify_err(e), 0) + 1
        finally:
            if fid:
                # 清理：删除本次创建的草稿，避免污染账套
                try:
                    await srv._post_raw("delete", "GL_VOUCHER", {"Ids": [fid]})
                    deleted += 1
                except Exception:
                    cleanup_fail += 1

        if (i + 1) % 10 == 0:
            print(f"  …进度 {i + 1}/{N}  成功 {ok}  已清理 {deleted}", flush=True)

    lats.sort()
    p50, p95, p99 = (_percentile(lats, 50), _percentile(lats, 95), _percentile(lats, 99))
    sr = ok / N if N else 0.0
    fail = N - ok
    print(f"\n[Level2 · Real K3 Benchmark] create_voucher ×{N}")
    print(f"  N        = {N}")
    print(f"  成功     = {ok}")
    print(f"  失败     = {fail}")
    print(f"  成功率   = {sr * 100:.1f}%")
    print(f"  延迟     = P50 {p50 * 1000:6.0f}ms | P95 {p95 * 1000:6.0f}ms | P99 {p99 * 1000:7.0f}ms")
    print(f"  Timeout  = {err_by_type.get('Timeout', 0)}")
    print(f"  Validate = {err_by_type.get('ValidateError', 0)}")
    print(f"  Save     = {err_by_type.get('SaveError', 0)}")
    print(f"  View     = {err_by_type.get('ViewError', 0)}")
    print(f"  Other    = {err_by_type.get('Other', 0)}")
    print(f"  清理     = 成功删除 {deleted}/{ok} 张，清理失败 {cleanup_fail} 张")

    # 护栏 1：相同合法凭证在稳定账套上必须 100% 成功
    assert ok == N, f"成功率不足 100%: {ok}/{N}，错误分布: {err_by_type}"
    # 护栏 2：P99 不得超过 30s（疑似超时/挂死）
    assert p99 < 30.0, f"P99 异常偏高（疑似超时/挂死）: {p99:.1f}s"
    # 护栏 3：账套 0 残留 —— 凡成功的必须都已删除
    assert deleted == ok, f"存在未清理的凭证：成功 {ok} 张但只删除 {deleted} 张（污染风险！）"
    assert cleanup_fail == 0, f"有 {cleanup_fail} 张凭证删除失败，可能残留账套"
