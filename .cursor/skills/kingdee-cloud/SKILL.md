---
name: kingdee-cloud
description: 通过本仓库的 kingdee-mcp 查询和操作金蝶云星空。用户提到金蝶、云星空、安装、采购订单、销售订单、库存、物料、审核、下推，或要配置 KINGDEE_* 连接时使用。
---

# 金蝶云星空（Kingdee Cloud）

本仓库提供的是 **kingdee-mcp**：第三方开源 MCP 服务器，用金蝶 WebAPI 操作金蝶云星空。它本身不是金蝶 ERP。金蝶云星空是商业产品，安装包和许可只能从金蝶开放平台获取，不能从本仓库或公共镜像静默安装。

## 何时使用

- 查采购/销售订单、库存、物料、客户、供应商
- 新建、提交、审核、反审核、下推、删除单据
- 查 form_id、字段、单据模板
- 配置或排查 `KINGDEE_*` / `MCP_SQLSERVER_*`

写操作会改 ERP 数据。执行前先确认单据类型、数量/金额、目标单号。

## 启动 MCP

在仓库根目录：

```powershell
python -m pip install -e ".[test]"
python -m kingdee_mcp.server
```

默认 stdio。远程调试可用：

```powershell
python -m kingdee_mcp.server --transport streamable-http --host 127.0.0.1 --port 8000
```

端点：`http://127.0.0.1:8000/mcp`

登录自检（需要真实账套凭据）：

```powershell
python -m kingdee_mcp.server --check
```

## 必需环境变量

从进程环境读取，不要写进仓库或 skill：

| 变量 | 说明 |
|------|------|
| `KINGDEE_SERVER_URL` | 必须以 `/k3cloud/` 结尾 |
| `KINGDEE_ACCT_ID` | 账套 ID |
| `KINGDEE_USERNAME` | 集成账号，不要用 Administrator |
| `KINGDEE_PASSWORD` | ValidateUser 登录密码 |

可选：`KINGDEE_LCID`（默认 `2052`）、`KINGDEE_AUTH_MODE`（`password` / `domain`）、`KINGDEE_DOMAIN`。

0.2.0 起只用账号密码登录。`KINGDEE_APP_ID` / `KINGDEE_APP_SEC` 已失效。

SQL Server 探查是可选能力，需要 `MCP_SQLSERVER_HOST`、`MCP_SQLSERVER_DATABASE`、`MCP_SQLSERVER_USER`、`MCP_SQLSERVER_PASSWORD`，以及本机 ODBC 驱动。默认驱动名是 `ODBC Driver 17 for SQL Server`。

没有这些变量时：

- `kingdee_list_forms`、`kingdee_get_fields` 仍可用，它们读本地 `FORM_CATALOG`
- 任何登录金蝶或查业务数据的工具都会失败
- `tests/test_integration.py` 和 `tests/e2e/` 会跳过

不要编造凭据，不要用占位 URL 冒充已连通。

## 调用约定

1. 不知道 `form_id` 时先 `kingdee_list_forms`，再 `kingdee_get_fields`。
2. 只读优先：`kingdee_query_*`、`kingdee_view_bill`。
3. 写操作走生命周期：Save（草稿）→ Submit（待审核）→ Audit（已审核）。优先 `kingdee_create_and_audit`、`kingdee_push_and_audit`。
4. 判断完成：`success == true` 且 `next_action == null`。Save 成功只表示草稿已生成。
5. 工具参数包在 `params` 里，模型是 `extra="forbid"`。
6. 结果用中文说明；金额、数量、日期保留原值。

常用 form_id：`PUR_PurchaseOrder` 采购订单，`SAL_SaleOrder` 销售订单，`STK_InStock` 采购入库，`SAL_OUTSTOCK` 销售出库，`STK_Inventory` 即时库存，`BD_Material` 物料，`BD_Customer` 客户，`BD_Supplier` 供应商。

更细的状态机、错误模式和 `next_action` 见 `examples/workflow-hints.md`。WorkBuddy 侧技能原文在 `skill/kingdee-query/SKILL.md`。

## 本地验证（不连金蝶）

```powershell
python -m pytest tests/test_server.py tests/test_tools_mock.py tests/test_harness.py -q
python scripts/check_harness.py --rules
```

完整单测：`python -m pytest tests/ -v`。真实账套测试需要上面的 `KINGDEE_*` 变量。

## 从零安装（最短路径）

用户只说“安装”时，按下面顺序做，不要重新摸索安装器，也不要先试 SQL Server 2022。服务端安装没有官方静默参数。下载和安装程序本身就要一个多小时，不要承诺 10 分钟装完。

1. 立刻用 Edge 打开 `https://open.kingdee.com`，登录后下载 V9.2 企业版 DVD、BOS 临时补丁、STD 临时补丁，保存到 `C:\KingdeeSetup\download`。账号从环境变量 `KINGDEE_OPEN_PHONE` / `KINGDEE_OPEN_PASSWORD` 读取，不要写进仓库或回复。
2. 下载开始后马上提权执行：`powershell -ExecutionPolicy Bypass -File scripts/kingdee-fast/install.ps1 -Step PrepareBase`。这一步安装 IIS 组件和 SQL Server 2025，排序规则 `Chinese_PRC_CI_AS`。
3. DVD 下载完成后提权执行 `-Step Extract`。必须用仓库里的 GBK 解压，否则会缺 `安装图片_01.png`。
4. 提权执行 `-Step Setup`。脚本用真实鼠标点击 `KingdeeAIG Install`，不要用 UI Automation Invoke，也不要先跑 `SETUP.exe /?`。
5. 用 Edge 打开 `http://localhost:8000/` 创建管理中心，再创建数据中心 `001`。请求管理中心时要带浏览器头；不要先改 `IsFilterClientIP`。
6. 提权执行 `-Step Patch`。脚本会先停服务和应用程序池，再打 BOS，然后打 STD。PT-163025 若已是 `9.2.953.8` 可跳过。
7. 业务站点首次登录会要求修改初始密码。改完后查询账套 ID，配置 `KINGDEE_SERVER_URL`、`KINGDEE_ACCT_ID`、`KINGDEE_USERNAME`、`KINGDEE_PASSWORD`，再跑 `python -m kingdee_mcp.server --check`。

已安装时先跑 `-Step Check`。`kingdee=True` 就不要重装。

## 金蝶云星空本体

私有云安装需要：金蝶开放平台账号下载安装包和补丁、Windows + IIS、SQL Server、管理中心注册账套、引入许可。体验和试用在金蝶官网申请，需要用户自己的手机号和企业信息。

官方入口：

- 开放平台：https://open.kingdee.com
- 体验专区：https://www.kingdee.com/experience/galaxy
- 试用申请：https://ik3cloud.kingdee.com/Trials/FreeApply?domain=MFC
- WebAPI 文档：https://openapi.open.kingdee.com/ApiDoc

没有用户提供的账套地址和账号时，只做到 MCP 安装、本地元数据查询和 mock 测试。
