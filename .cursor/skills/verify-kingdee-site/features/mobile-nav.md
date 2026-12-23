# Mobile menu

On a narrow window the top links collapse behind a menu button. Opening it shows 能力, 工具, 安装, 示例, 更新, and 留言板.

## Sub-features

- `nav-closed` hides the section links and shows `打开菜单`.
- `nav-open` reveals those links.
- `nav-follow` follows `工具` to the catalog.

## How to get to it (user POV)

- Narrow the window to 390 pixels wide and reload `http://127.0.0.1:41731/`.
- Choose the button named `打开菜单`.

## Driving it with verify_site.py

Preconditions:

- `verify_site.py doctor` prints `ok`.
- The browser viewport is 390 pixels wide. A fresh load after the resize is required.

- **Closed.** Reload the homepage. The button named `打开菜单` is present. The link named `能力` is not in the accessibility tree.
- **Open.** Choose `打开菜单`. Run the browser click on that button. The button name becomes `关闭菜单`, and links named `能力`, `工具`, `安装`, `示例`, `更新`, and `留言板` are present.
- **Follow.** Choose `工具`. The page is `tools.html` and the heading `支持的工具列表` is visible.
- **Proof.** Save an accessibility snapshot of the opened menu to `artifacts/mobile-nav/menu.txt`. The snapshot must include `关闭菜单` and `工具`.

## Gotchas

- `contact.js` creates the button after load. An HTTP fetch of `index.html` does not contain `打开菜单`. Reporting this feature from `drive homepage` is a false pass.
- Below 1100 pixels the GitHub control keeps its icon and drops the visible word GitHub. Do not require the word GitHub in the narrow header.
