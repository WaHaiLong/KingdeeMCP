# Kingdee MCP site verification map

Read this index before driving the site, then follow one feature file. The helper only automates the homepage. Other features need the browser steps in their own file.

## Baseline preconditions

- Launch with `python .cursor/skills/verify-kingdee-site/scripts/verify_site.py launch`.
- The site is the static files in `docs/`, served at `http://127.0.0.1:41731/` unless `VERIFY_SITE_PORT` is set.
- Run `doctor` and require `ok` plus that URL.
- Never drive a server this run did not start. Never start `kingdee-mcp` and never send a Kingdee password.

## Driving conventions

- Start from the launched homepage unless the feature names another file.
- Prefer the accessible name (`安装`, `工具列表`, `打开菜单`) over coordinates.
- HTTP proof comes from `verify_site.py drive homepage`.
- Browser proof uses the IDE browser on the same origin.
- Leave files under `artifacts/` in place during cleanup.

## Proof and skip reporting

- Record the feature id, the URL, and both the action and the resulting text.
- If JavaScript is required and the run only fetched HTML, report that entry point as not verified.
- Do not mark a skipped entry point verified through a different path.

## Features

- [Homepage](./homepage.md) covers the first screen, the install command, and the corrected sale-order example.
- [Tools catalog](./tools.md) covers the tool list page reached from the homepage.
- [Mobile menu](./mobile-nav.md) covers the narrow-screen menu. HTTP does not prove this.
- [WorkBuddy](./workbuddy.md) covers the WorkBuddy setup page linked from the install section.
