"""GL_VOUCHER 构造器基准测试（Benchmark）。

这是工程化六步的最后一步：在「模板 + 规则 + 测试 + 回归测试」都已具备后，
才能谈 Benchmark。本测试对 build_voucher_model 做纯函数压测：

  - 生成 N 个合成凭证（2~5 条分录，含维度科目/自由科目混合），全部借贷平衡；
  - 断言每个构造结果都符合"金蝶 Save 字段契约"（FDEBIT/FCREDIT/FDC + FDetailID 最小 flex）；
  - 统计构造耗时 P50 / P95 / P99，作为"确定性"的性能基线。

纯函数，无需联网 / 无需 KINGDEE_* 凭据，默认随 pytest 运行。
若只想跑基准：pytest tests/voucher/test_benchmark.py -s -o asyncio_mode=auto
"""
import sys
import time

import pytest

sys.path.insert(0, "src")

from kingdee_mcp.builders.voucher import VoucherEntry, build_voucher_model


# 合成案例的科目/维度池（仅用于压测构造器本身的性能与契约稳定性；
# 构建器不校验科目是否存在，只负责生成正确的 FNumber/FDetailID 结构）
_POOL = [
    ("1601", {"资产类别": 3}),
    ("2202.01", {"供应商": 100012}),
    ("6601", {}),          # 自由科目（无维度）
    ("2241", {}),          # 自由科目
]


def _make_case(i: int):
    """构造一个借贷平衡的合成凭证（2~5 条分录）。

    首条为全额借方 T，其余 n-1 条平分贷方 T/(n-1)，保证严格平衡。
    """
    n = 2 + (i % 4)                      # 2~5 条
    t = 100.0 + i
    per = t / (n - 1)
    entries = []
    acc0, d0 = _POOL[i % len(_POOL)]
    entries.append(VoucherEntry(account=acc0, explanation=f"借-{i}-0", debit=t, dimensions=d0))
    for j in range(1, n):
        acc, d = _POOL[(i + j) % len(_POOL)]
        entries.append(VoucherEntry(account=acc, explanation=f"贷-{i}-{j}", credit=per, dimensions=d))
    return entries


def _assert_contract(model: dict):
    """断言构造结果满足金蝶 Save 字段契约。"""
    assert "FEntity" in model and isinstance(model["FEntity"], list) and model["FEntity"]
    for row in model["FEntity"]:
        # 关键坑：金额/方向必须用元数据 Key（FDEBIT/FCREDIT/FDC），不是查询的 DEBIT/DC
        assert "FDEBIT" in row and "FCREDIT" in row, "缺少 FDEBIT/FCREDIT（误用了 PropertyName）"
        assert row.get("FDC") in ("1", "-1"), "FDC 必须是字符串 1 / -1"
        # FDetailID 若存在，必须是最小 flex 对象（无组合 Id / 无 *_Id / OPCODE 兄弟键）
        fid = row.get("FDetailID")
        if fid is not None:
            assert isinstance(fid, dict) and all(
                k.startswith("Flex") and set(v.keys()) == {"Id"} for k, v in fid.items()
            ), f"FDetailID 形态非法: {fid}"
    # 借贷平衡
    tot_d = sum(r["FDEBIT"] for r in model["FEntity"])
    tot_c = sum(r["FCREDIT"] for r in model["FEntity"])
    assert round(tot_d, 6) == round(tot_c, 6), "构造结果借贷不平衡"


@pytest.mark.parametrize("idx", range(60))   # 60 个契约用例，覆盖多类科目组合
def test_builder_contract(idx):
    model = build_voucher_model(entries=_make_case(idx), doc_date="2020-02-28")
    _assert_contract(model)


def _percentile(sorted_vals, q):
    if not sorted_vals:
        return 0.0
    k = max(0, min(len(sorted_vals) - 1, int(round((q / 100) * (len(sorted_vals) - 1)))))
    return sorted_vals[k]


def test_benchmark_throughput():
    """构造器性能基线：N 次构造的 P50/P95/P99 耗时。"""
    N = 300
    samples = []
    for i in range(N):
        t0 = time.perf_counter()
        model = build_voucher_model(entries=_make_case(i), doc_date="2020-02-28")
        dt = time.perf_counter() - t0
        _assert_contract(model)             # 每次仍校验契约，性能与正确性不割裂
        samples.append(dt * 1000.0)         # ms

    samples.sort()
    p50, p95, p99 = (_percentile(samples, 50), _percentile(samples, 95), _percentile(samples, 99))
    print(f"\n[Benchmark] build_voucher_model x{N}")
    print(f"  P50={p50:.3f}ms  P95={p95:.3f}ms  P99={p99:.3f}ms  "
          f"avg={sum(samples)/len(samples):.3f}ms  max={samples[-1]:.3f}ms")
    # 性能护栏：构造本身应是亚毫秒级纯函数（不含网络），超 5ms 视为异常
    assert p99 < 5.0, f"构造器 P99 异常偏高: {p99:.3f}ms"
