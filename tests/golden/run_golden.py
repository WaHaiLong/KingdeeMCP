# -*- coding: utf-8 -*-
"""
深圳智联电梯 黄金测试数据集 —— K3 真机运行器。

模式：
  MODE="validate" 仅用 kingdee_validate_bill 校验 9 张推导凭证（不落库），
                   用于真机验证科目 FNumber 真实性（尤其增值税明细），不污染 K3。
  MODE="run"      校验→保存→反查→与引擎标准答案比对→删除（0 残留）。

期间：所有凭证 doc_date 已是 2020-02（打开期间），符合 K3 当前限制。
"""
import asyncio
import json
import os
import sys

# 载入 kingdee 连接环境变量（来自 mcp.json 的 kingdee server）
_MCP = json.load(open(os.path.expanduser("~/.workbuddy/mcp.json")))["mcpServers"]["kingdee"]["env"]
for k, v in _MCP.items():
    os.environ[k] = v

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from engine import compute, to_k3_entries  # noqa: E402
from kingdee_mcp.builders.voucher import build_voucher_model  # noqa: E402
from kingdee_mcp.server import kingdee_validate_bill, kingdee_create_voucher, kingdee_delete_bills  # noqa: E402
from kingdee_mcp.server import SaveInput, CreateVoucherInput, BillIdsInput  # noqa: E402

MODE = "validate"  # "validate" | "run"


async def validate_all():
    res = compute()
    print(f"推导凭证数: {len(res.vouchers)}  内部勾稽: {res.checks}\n")
    all_ok = True
    for v in res.vouchers:
        entries = to_k3_entries(v)
        model = build_voucher_model(entries=entries, book="001", org="100",
                                    voucher_group="PRE001", doc_date=v.date)
        raw = await kingdee_validate_bill(SaveInput(form_id="GL_VOUCHER", model=model))
        d = json.loads(raw)
        ok = d.get("ok") is True
        all_ok = all_ok and ok
        flag = "OK " if ok else "ERR"
        print(f"[{flag}] 凭证#{v.vid} {v.date} {v.desc}")
        if not ok:
            print("      ", json.dumps(d, ensure_ascii=False)[:500])
    print(f"\n校验汇总: {'全部通过' if all_ok else '存在失败（见上）'}")
    return all_ok


async def run_all():
    res = compute()
    created_ids = []
    for v in res.vouchers:
        entries = to_k3_entries(v)
        out = json.loads(await kingdee_create_voucher(CreateVoucherInput(
            entries=entries, doc_date=v.date)))
        if not out.get("ok"):
            print(f"凭证#{v.vid} 创建失败: {json.dumps(out, ensure_ascii=False)[:400]}")
            continue
        bid = out.get("bill_id")
        created_ids.append(str(bid))
        print(f"已创建 凭证#{v.vid} bill_id={bid} bill_no={out.get('bill_no')}")
    # TODO: 反查 + 与 res 标准答案比对（下一迭代）
    # 清理：删除全部
    if created_ids:
        del_r = await kingdee_delete_bills(BillIdsInput(form_id="GL_VOUCHER", bill_ids=created_ids))
        print("清理:", json.dumps(json.loads(del_r), ensure_ascii=False)[:300])


if __name__ == "__main__":
    if MODE == "validate":
        asyncio.run(validate_all())
    else:
        asyncio.run(run_all())
