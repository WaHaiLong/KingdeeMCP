---
name: verify-bill-lifecycle
description: "Formally check Kingdee MCP write results: a successful save/submit/audit/unaudit/delete/push may claim the flow is finished only when DOC_LIFECYCLE leaves the bill 已审核 or 已删除. Use when changing _result_status, DOC_LIFECYCLE, or any tool that copies next_action from them."
---

# Bill lifecycle result check

A successful write may tell the agent the flow is finished (`next_action` is None) only when `DOC_LIFECYCLE` says the bill is now 已审核 or 已删除. Otherwise the result must name the next step. Harm: the agent treats a draft, a pending bill, or an unknown operation as done and stops before submit or audit, or it retries a step the lifecycle says is finished.

The check runs the real `kingdee_mcp.server._result_status` on every operation in `DOC_LIFECYCLE` plus one unknown name, for both `IsSuccess` true and false. It is not a hand model. Python has no model checker wired into this repo; the input space here is finite (seven names × two success flags), so executing the function covers that scope. TLA+ would restate the table and can drift from `_result_status`.

## When a change touches this

Re-run the check if the diff touches any of:

- `src/kingdee_mcp/server.py` function `_result_status`
- `src/kingdee_mcp/server.py` constant `DOC_LIFECYCLE`
- a tool that sets `next_action` itself instead of calling `_result_status` (those tools are outside this check; see scope)

## Run

From the repo root:

```bash
python verification/check_bill_lifecycle.py
```

No extra install. Uses the working tree's `src/` on `PYTHONPATH` inside the script. Runtime is under a second.

Exit 0 means the property holds for every case in scope. Exit 1 prints each counterexample as `op`, success flag, `next_action`, and the lifecycle `to` state.

## Known findings at the last sync

Sync commit: `33e7de2d07607136b174b20bc0f000c4b1ecf790`. Confirmed against the working tree of `src/kingdee_mcp/server.py` on 2026-12-09. `server.py` already differed from that commit before this check was added; re-read `_result_status` and `DOC_LIFECYCLE` if that file changes, then move this commit forward only after the script's counterexamples still match the code you just read.

The current code fails the property in two places. Do not treat those two lines as a pass, and do not delete them from this list unless you have read the code and confirmed the behavior changed on purpose.

1. `unaudit` success: `next_action` is None, but `DOC_LIFECYCLE["unaudit"]["to"]` is 待审核. The function comment says None means 流程完成. The lifecycle description says the bill can be edited and submitted again. An agent can stop while the bill is still 待审核.
2. `not_a_real_op` success: the name is absent from `DOC_LIFECYCLE`, and `_result_status` still sets `next_action` to None via `dict.get`. A typo'd operation that Kingdee accepted looks finished.

Every other in-scope case matches the property: `save` asks for `submit`, `submit` asks for `audit`, `audit` and `delete` are finished because they land on 已审核 and 已删除, `push` asks for `submit+audit`, and a failed response has no `next_action`.

A new line, or the disappearance of one of the two lines above, means the code or the checker changed. Read both before editing the list. Move the sync commit forward only after that reading shows the script still describes the code.

## Tell a bug from a modeling error

- The counterexample names an `op` that exists in `DOC_LIFECYCLE`, and `_result_status` really returns that `next_action` for `IsSuccess: true`: that is a product finding. Leave the code alone unless the user asks for a fix.
- The counterexample names `not_a_real_op`: that is the unknown-operation finding above, not a Kingdee response.
- The script cannot import `kingdee_mcp.server`: the environment is missing `mcp` or `httpx`, or `src/` moved. That is a setup failure, not a lifecycle bug.
- A tool builds its own `next_action` and never calls `_result_status`: this check does not see it. Say so instead of reporting a pass for that tool.

## Scope

Covered: `_result_status` and `DOC_LIFECYCLE` only.

Not covered: tools that assign `next_action` themselves after calling `_result_status` (search `next_action =` in `server.py`), Kingdee actually rejecting an illegal status transition, field payloads, or session retry. A pass is not a pass for those paths.

## Keep it in step

After an intentional lifecycle change, run the script, compare the printed lines to the list above, update the list so it matches the code you read, and replace the sync commit with the commit you just confirmed.
