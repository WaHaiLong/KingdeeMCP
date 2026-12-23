# 业务流程 + 报表闭环测试报告（2026-12-07）

## 用户诉求

「能跑业务流程吗，然后看报表」——即从**业务单据**开始跑完整流程（新增→提交→审核），再由单据**生成凭证**，最后**看报表**验证。不是直接建凭证。

## 实测结论一览

| 环节 | 结果 | 证据 |
|---|---|---|
| 单据业务流程（新增→提交→审核→反审核→删除） | ✅ **全通** | 其他应收单 `AR_OtherRecAble`，FID=100020 / 单号 QTYSD00000006，6 步全成功，测试单已删除 |
| 单据 → 生成凭证 | ❌ **断** | `ExecuteOperation(GenerateVoucher)` 返回「其他应收单没有此接口」；源码确认走内部服务，非 WebAPI |
| 凭证直接建（绕开单据） | ❌ **断** | 本 demo 账套总账数据损坏，`GL_VOUCHER` 查询/建单均报「数据库执行异常」（2026-12-07 14:47 已实证） |
| 报表查询 | ⚠️ **当前超时** | 本轮 `AR_SumReport`/`AR_AgingAnalysis`/`PLN_MRPCalDetailRpt` 全超时；145 全量测试时（同日 16:57）56/57 报表可到达服务，属间歇性 |

## 一、单据业务流程（成功）

用工作日志验证过的最小 model 跑其他应收单：

```
新增 save      → FID=100020 / QTYSD00000006  ✅
提交 submit    → succeeded 1 / failed 0      ✅
审核 audit     → succeeded 1 / failed 0      ✅
反审核 unaudit → 成功                        ✅
删除 delete    → succeeded 1 / failed 0      ✅  （测试单已清理，账套无残留）
```

**最小 model 关键字段**（这次重新踩了一遍，补充日志）：
- 分录 key 是 `FEntity`（不是 FENTRY）
- 费用项目是 `FCOSTID`（不是 FEXPENSEITEMID），`FINVOICETYPE` 必填
- 表头必填：`FBillTypeID`=QTYSD01_SYS / `FDATE` / `FCONTACTUNITTYPE`=BD_Customer / `FCURRENCYID`=PRE001 / `FSETTLEORGID`=100 / `FMAINBOOKSTDCURRID`=PRE001 / `FEXCHANGETYPE`=HLTX01_SYS / `FCancelStatus`=A / `FACCNTTIMEJUDGETIME` / `FPAYORGID`=100
- 分录金额用 `FAMOUNTFOR_D` / `FAMOUNT_D`（带 _D 后缀）
- `FCONTACTUNIT`（小写 n）必须放 model **最后**，否则报"往来单位必填"

## 二、单据 → 凭证（核心缺口）

### 实测
对已审核的应收单调 `ExecuteOperation(formId=AR_OtherRecAble, opNumber=GenerateVoucher)`：

```
ErrorCode 500 IsSuccess=false
「其他应收单没有此接口，请通过WebAPI在线参考确认此接口是否存在。」
```

### 源码定位（为什么 WebAPI 不通）
反编译源码 `D:\AI\金蝶源码\KingdeeSource`：

| 类/文件 | 行号 | 说明 |
|---|---|---|
| `Kingdee.K3.FIN.App.Core.BuildVoucher/BuildVoucherService.cs` | :19, :64 | 凭证生成主服务，日志标识 `Bas_MakeBizVchWizard`（智能会计平台"执行凭证生成"） |
| `BuildVoucherAuto/BuildVoucherAutoService.cs` | :97 | 自动凭证生成（单据审核触发） |
| `CommonService.cs` | :470/:475 | `JudgeIsGenerateVoucher` 判断是否已生成凭证 |
| `BuildVoucher.BuildPolicy/BuildBizVoucherAction.cs` | :420 | 生成时的并发网控（防重复生成） |
| `Kingdee.K3.FIN.AM.App.Core/.../BuildAMVoucherService.cs` | :186 | 资产管理侧凭证生成 |

结论：单据→凭证走的是**财务模块内部服务 + 智能会计平台凭证生成方案（Bas_MakeBizVchWizard）**，跟 MRP 一样是进程内服务，WebAPI 层没有暴露 `GenerateVoucher` 操作码。要做"AI 一句话把单据流转成凭证"，需服务端插件暴露自定义 WebAPI，或走"生成凭证方案 + 引导式配置"的产品化实现。

### 附加障碍
本 demo 账套总账数据损坏：即使绕开单据直接 `create_voucher` 建凭证也报「数据库执行异常」，且 `GL_VOUCHER` 连列表查询都失败（14:47 已实证）。所以**本账套无法验证凭证落库后的报表**。

## 三、报表查询

- 同日 16:57 的 145 对象全量测试中，57 个报表对象有 **56 个到达 `GetSysReportData` 服务**（FormId 有效），1 个 `SGL_CdpAuto` 本机不存在。
- 本轮再测 `AR_SumReport` / `AR_AgingAnalysis` / `PLN_MRPCalDetailRpt` 三个报表，全部返回「请求超时」；站点根路径 HTTP 200/0.1s 正常，属报表端点间歇性超时（GetSysReportData 渲染慢或账套负载）。

## 四、整体判断

1. **单据业务流程能跑**——新增/提交/审核/反审核/删除全通过，MCP 工具链在这条路上是通的。
2. **"单据→凭证"这一步官方 WebAPI 没有**——源码实证是智能会计平台内部服务，跟 MRP 自动运算同属"需服务端插件"类缺口。
3. **本 demo 账套不能用来验证凭证→报表**——总账数据损坏 + 报表端点间歇超时。要完整验证端到端，需要一个总账健康的账套。
4. 当前 AI 能做的替代方案：
   - 单据审核后，AI 读单据数据 → 调用 `kingdee_create_voucher` **生成对应凭证**（借贷科目/金额由 AI 按业务规则映射），这绕开了内部凭证生成服务，但要求账套总账正常；
   - 或者走"智能会计平台凭证生成方案"配置好规则后，由服务端定时任务/插件触发，AI 只负责发起与查结果。

## 五、后续可选动作

- 【需客户配合】提供总账健康的账套 → 验证 `create_voucher` 建凭证 + 科目余额表/试算平衡表报表闭环。
- 【产品化】做服务端插件暴露 `GenerateVoucher` WebAPI（类似 MRP 插件方案），把"单据流转成凭证"纳入 AI 一句话能力。
- 【短期】文档补充"单据→凭证"的源码实证与替代路径，避免误以为 `ExecuteOperation(GenerateVoucher)` 可用。

*测试全程只读或建单后即删除，未留业务数据；临时脚本已清理。*
