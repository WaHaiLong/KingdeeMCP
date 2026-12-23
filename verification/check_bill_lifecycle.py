"""Exhaustive check of kingdee_mcp.server._result_status against DOC_LIFECYCLE.

Property: after a successful write, the result may say the flow is finished
(next_action is None) only when that operation's lifecycle `to` state is
已审核 or 已删除. Every other success must name a next step. A failed
response must not carry next_action. An operation absent from DOC_LIFECYCLE
must not look finished.

Run: python verification/check_bill_lifecycle.py
Exit 0 when the property holds for every operation. Exit 1 and print each
counterexample in code terms. This script does not change product code.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kingdee_mcp.server import DOC_LIFECYCLE, _result_status  # noqa: E402

TERMINAL = {"已审核", "已删除"}
UNKNOWN_OP = "not_a_real_op"


def _response(ok: bool) -> dict:
    return {
        "Result": {
            "ResponseStatus": {"IsSuccess": ok},
            "FID": "100234",
            "FBillNo": "SO2024001",
        }
    }


def findings() -> list[str]:
    found: list[str] = []
    ops = list(DOC_LIFECYCLE) + [UNKNOWN_OP]
    for op in ops:
        entry = DOC_LIFECYCLE.get(op)
        for ok in (True, False):
            out = _result_status(_response(ok), op)
            has_next = "next_action" in out
            if not ok:
                if has_next:
                    found.append(
                        f"{op} failed (IsSuccess false) but _result_status still set next_action={out.get('next_action')!r}"
                    )
                continue
            actual = out.get("next_action")
            if entry is None:
                if actual is None:
                    found.append(
                        f"{op} is not in DOC_LIFECYCLE, but a successful _result_status omits a next step "
                        "(next_action is None, which the function treats as 流程完成)"
                    )
                continue
            if actual != entry["next_action"]:
                found.append(
                    f"{op} success next_action={actual!r} but DOC_LIFECYCLE[{op!r}]['next_action']={entry['next_action']!r}"
                )
            finished = actual is None
            terminal = entry["to"] in TERMINAL
            if finished != terminal:
                found.append(
                    f"{op} success: next_action={actual!r}, lifecycle to={entry['to']!r}. "
                    + (
                        "The result says the flow is finished, but the bill is not 已审核 or 已删除."
                        if finished
                        else "The bill is terminal, but the result still asks for another step."
                    )
                )
    return found


def main() -> int:
    found = findings()
    if not found:
        print("pass: successful writes look finished only for 已审核 and 已删除")
        return 0
    print(f"fail: {len(found)} counterexample(s)")
    for item in found:
        print(f"- {item}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
