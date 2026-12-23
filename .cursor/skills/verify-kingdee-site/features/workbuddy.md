# WorkBuddy setup

The install section links to a page that shows the WorkBuddy MCP config and the re-trust step.

## Sub-features

- `workbuddy-open` opens the page from the install section.
- `workbuddy-config` shows `uvx` and the four `KINGDEE_` variables.
- `workbuddy-retrust` tells the reader that saving the file is not enough.

## How to get to it (user POV)

- On the homepage, go to `安装`, then choose `WorkBuddy 接入说明`.
- Open `workbuddy.html` directly.
- Choose `在 WorkBuddy 中使用` in the footer.

## Driving it with verify_site.py

Preconditions:

- `verify_site.py doctor` prints `ok`.

- **Direct open.** Fetch `http://127.0.0.1:41731/workbuddy.html`. Status 200. The body contains `在 WorkBuddy 中使用` and `~/.workbuddy/mcp.json`.
- **Config.** The same body contains `"command": "uvx"` and `KINGDEE_PASSWORD`.
- **Re-trust.** The body contains `重新信任`.
- **Homepage entry.** In the browser, open the homepage, go to the region headed `安装`, and choose `WorkBuddy 接入说明`. The heading `在 WorkBuddy 中使用` is visible.
- **Proof.** Save the response or a snapshot that shows the heading and `重新信任` under `artifacts/workbuddy/`.

## Gotchas

- The page tells the reader not to commit the config. The verification run must not copy a real password into the proof. The sample value `金蝶账号密码` is enough.
- Copying the sample with the on-page button needs a browser and clipboard permission. The text check above does not prove the button.
