# Homepage

The homepage tells a visitor what the server does, how to start it, and shows tool calls that match the real parameters.

## Sub-features

- `home-open` shows the product title and the 安装 action.
- `home-command` shows the client start command `uvx kingdee-mcp`.
- `home-sale-example` shows a customer filter on `FCustId.FNumber`, not a supplier field.
- `home-save-example` shows a purchase order whose material line sits under `FPOOrderEntry`.

## How to get to it (user POV)

- Open `http://127.0.0.1:41731/`.
- Open `http://127.0.0.1:41731/index.html`.

## Driving it with verify_site.py

Preconditions:

- `verify_site.py doctor` prints `ok`.

- **Open.** Request the homepage. Run `python .cursor/skills/verify-kingdee-site/scripts/verify_site.py drive homepage`. Exit code `0`. `artifacts/homepage/proof.json` has `"status": 200` and `"missing": []`.
- **Command.** Read `artifacts/homepage/body.html`. It contains `uvx kingdee-mcp` and the heading text `让 AI 直接操作金蝶云星空`.
- **Sale example.** `body.html` contains `FCustId.FNumber` and does not contain `FSupplierNumber`.
- **Save example.** `body.html` contains `FPOOrderEntry` and `form_id: "PUR_PurchaseOrder"`.
- **Proof.** Keep `artifacts/homepage/proof.json` and `artifacts/homepage/body-excerpt.html`. They must still be present after cleanup.

## Gotchas

- `drive homepage` reads raw HTML. It does not click. A missing string is a content failure, not a browser failure.
- The command appears twice (the side panel and the install steps). One occurrence is enough for this feature.
- Shields.io images are no longer on the homepage. Do not fail the run because those image URLs are absent.
