# Tools catalog

The tools page lists every MCP tool the site claims, grouped by business area, with the same counts as the homepage.

## Sub-features

- `tools-open` opens the catalog from the homepage.
- `tools-count` shows the same tool total the homepage states.
- `tools-transfer` distinguishes the two transfer-request tools.

## How to get to it (user POV)

- Choose `工具列表` on the homepage.
- Choose `工具` in the top navigation.
- Open `tools.html` directly.

## Driving it with verify_site.py

Preconditions:

- `verify_site.py doctor` prints `ok`.
- Homepage drive is not required first, but the browser entry points start there.

- **Direct open.** Fetch `http://127.0.0.1:41731/tools.html`. The response status is 200 and the body contains `支持的工具列表` and `共 102 个工具，覆盖 17 大业务域`.
- **Homepage entry.** In the browser, choose the link named `工具列表`. The address ends with `tools.html` and the heading `支持的工具列表` is visible.
- **Nav entry.** Choose the link named `工具`. The same heading is visible.
- **Transfer names.** The body contains `kingdee_query_transfer_apply` and `kingdee_query_stock_transfer_apply` with different Chinese descriptions.
- **Proof.** Save the response body or an accessibility snapshot that shows the heading and the `98` count under `artifacts/tools/`. The helper does not write this directory; the browser run does.

## Gotchas

- The helper's `drive` command only accepts `homepage`. Fetching `tools.html` is a separate request, not `drive tools`.
- If the homepage count and this heading disagree, report a failure. Do not update either number inside the verification run.
