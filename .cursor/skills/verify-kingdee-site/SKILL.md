---
name: verify-kingdee-site
description: "Drive the Kingdee MCP static docs site the way a visitor does and keep proof. Use when changing docs/index.html, docs/tools.html, docs/workbuddy.html, or docs/assets. Do not use it to call a live Kingdee account."
---

# Verify the Kingdee MCP site

The visitor-facing surface in this repo is the static site under `docs/`. The MCP server (`kingdee-mcp`) is a second surface. Do not start it for this skill: it logs into a Kingdee account and can write bills. Two site servers may run only on different `VERIFY_SITE_PORT` values, each with its own state file; the helper keeps a single state file, so refuse a second launch on that file.

Proof artifacts go to `.cursor/skills/verify-kingdee-site/artifacts/` and stay there after cleanup.

## Launch

From the repo root:

```bash
python .cursor/skills/verify-kingdee-site/scripts/verify_site.py launch
```

Ready when the command prints `ready pid=... url=http://127.0.0.1:41731/`. The server is `python -m http.server` bound to `127.0.0.1`, rooted at `docs/`. No database and no seed. Set `VERIFY_SITE_PORT` before launch to pick another port.

## Doctor

```bash
python .cursor/skills/verify-kingdee-site/scripts/verify_site.py doctor
```

Worth driving only when this prints `ok` with the pid from the state file and the homepage title text is present. A port that answers but was not started by `launch` is not this instance.

## Drive

HTTP checks see the HTML the server returns. They do not run `contact.js`, so they do not prove the mobile menu button. For a click path, use the IDE browser on the same URL and the accessible names in the feature file.

Homepage, the path this helper can prove:

```bash
python .cursor/skills/verify-kingdee-site/scripts/verify_site.py drive homepage
```

A pass writes `artifacts/homepage/proof.json` and `artifacts/homepage/body.html`. The JSON has an empty `missing` list. The HTML contains `uvx kingdee-mcp` and `FCustId.FNumber`.

## Evidence

Capture the request URL, the HTTP status, and the resulting HTML facts, not only a screenshot of the final viewport. A browser proof adds an accessibility snapshot that includes the control you used and the heading or text that changed. Do not mock the site. Do not treat a unit test of a string as a substitute for this drive.

## Cleanup

```bash
python .cursor/skills/verify-kingdee-site/scripts/verify_site.py cleanup
```

This kills the pid recorded at launch and deletes `run-state.json`. It does not delete `artifacts/`. After cleanup, `artifacts/homepage/proof.json` must still exist.

## Helpers

`python .cursor/skills/verify-kingdee-site/scripts/verify_site.py` with `launch`, `doctor`, `drive homepage`, or `cleanup`.
