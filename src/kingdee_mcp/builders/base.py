"""业务单据写入工具的统一基类（ERP MCP Builder Framework 的核心）。

设计目标：把所有「业务型 MCP 工具」共用的端到端链路抽到一个基类里，
让每个具体单据（凭证 / 采购订单 / 销售订单 / 库存 / 应收 / 应付 …）只写业务语义，
不重写「维度解析 → 校验 → 保存 → 反查」这一套易错管线。

子类必须实现（业务语义部分）
---------------------------
- ``FORM_ID``            : K3 表单标识，如 ``"GL_VOUCHER"`` / ``"PUR_PurchaseOrder"``
- ``build_model(biz, fdetails)`` : 业务语义 → 金蝶 Save 内部模型（元数据 Key，非 PropertyName）
- ``business_checks(model)``     : 本地业务校验（K3 Validate 对某些单据宽松，必须自己兜底）
- ``entry_dimensions(biz)``      : 每条分录的 ``{account, dimensions}`` 或 ``None``，供动态维度解析

基类提供（共享、不重写）
-----------------------
- 动态维度解析（``DimensionResolver`` → ``materialize_fdetail``）
- ``create()`` 管线：resolve → build_model → business_checks → validate → save → view
- ``_save / _view / _delete``（走 ``server._post_raw``）
- ``l2_regression()``：框架级真机回归器（create→verify→delete，0 残留护栏）

真机门原则（本框架的灵魂）
-------------------------
本地 ``pytest`` 通过只说明代码符合测试；任何 Builder 必须过 ``l2_regression``
（真实 K3 ×N 次、100% 成功、P99<30s、账套 0 残留）才能宣称「在真实 ERP 里工作」。
"""
from __future__ import annotations

import asyncio
import json
import time
import warnings
from abc import ABC, abstractmethod
from typing import Awaitable, Callable, Dict, List, Optional

from kingdee_mcp.builders.dimension import DimensionResolver


def _bill_id_from_view(view: dict) -> str:
    rs = view.get("Result", view) if isinstance(view, dict) else {}
    inner = rs.get("Result", rs) if isinstance(rs, dict) else {}
    return str(inner.get("FID") or inner.get("Id") or rs.get("Id") or rs.get("FID") or "")


def _classify_err(e: Exception) -> str:
    """把异常归类到 Timeout/Validate/Save/View/Other，用于错误类型分布统计。"""
    if isinstance(e, (TimeoutError, asyncio.TimeoutError)):
        return "Timeout"
    msg = repr(e).lower()
    if "timeout" in msg or "connecterror" in msg or "readerror" in msg:
        return "Timeout"
    if "validate" in msg:
        return "ValidateError"
    if "save" in msg:
        return "SaveError"
    if "view" in msg:
        return "ViewError"
    return "Other"


def _percentile(sorted_vals: List[float], q: int) -> float:
    if not sorted_vals:
        return 0.0
    k = max(0, min(len(sorted_vals) - 1, int(round((q / 100) * (len(sorted_vals) - 1)))))
    return sorted_vals[k]


class BusinessBuilder(ABC):
    """所有业务单据写入工具的统一基类。

    参考实现：``kingdee_mcp.builders.voucher.VoucherBuilder``（GL_VOUCHER）。
    新增一个单据工具 = 复制 VoucherBuilder，改 ``FORM_ID`` + ``build_model`` +
    ``business_checks`` + ``entry_dimensions``，然后用 ``l2_regression`` 过真机门。
    """

    FORM_ID: str                                  # 子类必填
    ENTRY_KEY: str = "FEntity"                    # 分录节点 key（K3 默认 FEntity）

    def __init__(self, resolver: Optional[DimensionResolver] = None):
        self.resolver = resolver or DimensionResolver()

    # ── 子类必须实现 ──────────────────────────────────────────────
    @abstractmethod
    def build_model(self, biz: dict, fdetails: List[Optional[dict]]) -> dict:
        """业务语义 → 金蝶 Save 内部模型（**元数据 Key**，如 FDEBIT/FCREDIT/FDC）。"""

    @abstractmethod
    def business_checks(self, model: dict) -> None:
        """本地业务校验；不抛异常即通过。K3 Validate 对某些单据宽松，必须自己兜底。"""

    @abstractmethod
    def entry_dimensions(self, biz: dict) -> List[Optional[dict]]:
        """每条分录的 ``{account, dimensions}`` 或 ``None``，供基类动态解析 FDetailID。"""

    # ── 共享：动态维度解析 ─────────────────────────────────────────
    async def _resolve_fdetails(self, biz: dict, org: str) -> List[Optional[dict]]:
        from kingdee_mcp.builders.dimension import materialize_fdetail
        out: List[Optional[dict]] = []
        for spec in self.entry_dimensions(biz):
            if not spec:
                out.append(None)
            else:
                out.append(await materialize_fdetail(
                    spec["account"], spec.get("dimensions", {}), org, self.resolver))
        return out

    # ── 共享：端到端管线 ───────────────────────────────────────────
    def _assert_kd_success(self, resp: dict, op: str) -> None:
        rs = resp.get("Result", resp)
        st = rs.get("ResponseStatus", {}) if isinstance(rs, dict) else {}
        if not st.get("IsSuccess", False):
            errs = [e.get("Message", "") for e in st.get("Errors", [])]
            raise RuntimeError(f"金蝶 {op} 失败: {errs}")

    async def create(
        self,
        biz: dict,
        *,
        org: str = "100",
        validate: bool = True,
        verify: bool = True,
        clean: bool = False,
    ) -> dict:
        """端到端创建单据：维度解析 → 构造模型 → 本地校验 → 服务端校验 → 保存 → 反查。

        依赖 ``kingdee_mcp.server`` 的 ``_post_raw`` / ``kingdee_validate_bill``（需 KINGDEE_*/KD_* 环境变量）。
        返回 view 反查到的单据对象（verify=False 时返回 ``{"Id": ...}``）。
        异常统一抛 ``RuntimeError``。
        """
        import kingdee_mcp.server as srv

        # 0) 把每条分录的业务维度（如 {"supplier": "供应商A"}）动态解析成 FDetailID
        fdetails = await self._resolve_fdetails(biz, org)

        # 1) 业务语义 → 金蝶 Save 模型
        model = self.build_model(biz, fdetails)

        # 2) 本地业务校验（本地证明）
        self.business_checks(model)

        # 3) 服务端校验（K3 真实校验 + 单据本地业务校验；接口不可用时 server 侧优雅降级）
        if validate:
            vj = json.loads(await srv.kingdee_validate_bill(
                srv.SaveInput(form_id=self.FORM_ID, model=model)))
            if not vj.get("ok"):
                sverr = (vj.get("server_validate", {}) or {}).get("errors") or []
                errs = (
                    sverr
                    + (vj.get("gl_checks") or [])
                    + [{"message": f"缺失顶层必填: {m}"} for m in (vj.get("missing_required") or [])]
                    + [{"message": f"分录问题: {ei}"} for ei in (vj.get("entry_issues") or [])]
                    + [{"message": s} for s in (vj.get("suggestions") or [])]
                )
                raise RuntimeError(f"{self.FORM_ID} 校验未通过: {errs}")

        # 4) 保存
        sres = await srv._post_raw("save", self.FORM_ID, model)
        rs = sres.get("Result", sres) if isinstance(sres, dict) else {}
        st = rs.get("ResponseStatus", {}) if isinstance(rs, dict) else {}
        if not st.get("IsSuccess", False):
            errs = srv._parse_kingdee_errors(sres)
            raise RuntimeError(f"{self.FORM_ID} 保存失败: {errs}")
        bill_id = (rs.get("Id") or rs.get("FID")
                   or sres.get("fid") or sres.get("bill_no"))
        if not bill_id:
            raise RuntimeError(f"保存成功但未返回 Id: {sres}")

        # 5) 反查验证（可选）
        if verify:
            view = await srv._post_raw("view", self.FORM_ID, {"Id": bill_id})
            self._assert_kd_success(view, "view")
            result = view
        else:
            result = {"Id": bill_id}

        # 6) 建完即删（L2 回归用，保证账套 0 残留）
        if clean:
            await srv._post_raw("delete", self.FORM_ID, {"Ids": [bill_id]})

        return result

    # ── 共享：框架级真机回归器 ─────────────────────────────────────
    async def l2_regression(
        self,
        make_biz: Callable[[int], dict],
        *,
        n: int = 100,
        org: str = "100",
    ) -> dict:
        """框架级 L2 真机回归：在真实 K3 上跑 ``create`` ×N 次，统计成功率/分位/错误分布，且账套 0 残留。

        ``make_biz(i)`` 必须产出第 i 次迭代的业务输入（与 ``build_model`` 期望的 ``biz`` 同构）。
        每次创建成功后立即删除（create→verify→delete），护栏断言「删除张数 == 成功张数」。

        返回统计字典，并在断言失败时抛 ``AssertionError``（护栏失败 = 真机门没过）。
        """
        import kingdee_mcp.server as srv

        lats: list = []
        ok = 0
        deleted = 0
        cleanup_fail = 0
        err_by_type: Dict[str, int] = {}

        for i in range(n):
            fid = None
            try:
                biz = make_biz(i)
                t0 = time.perf_counter()
                view = await self.create(biz, org=org, validate=True, verify=True, clean=False)
                dt = time.perf_counter() - t0
                fid = _bill_id_from_view(view)
                lats.append(dt)
                ok += 1
            except Exception as e:                       # noqa: BLE001
                err_by_type[_classify_err(e)] = err_by_type.get(_classify_err(e), 0) + 1
            finally:
                if fid:
                    try:
                        await srv._post_raw("delete", self.FORM_ID, {"Ids": [fid]})
                        deleted += 1
                    except Exception:
                        cleanup_fail += 1

            if (i + 1) % 10 == 0:
                print(f"  …进度 {i + 1}/{n}  成功 {ok}  已清理 {deleted}", flush=True)

        lats.sort()
        p50, p95, p99 = (_percentile(lats, 50), _percentile(lats, 95), _percentile(lats, 99))
        sr = ok / n if n else 0.0

        # 护栏 1：相同合法单据在稳定账套上必须 100% 成功
        assert ok == n, f"成功率不足 100%: {ok}/{n}，错误分布: {err_by_type}"
        # 护栏 2：P99 不得超过 30s（疑似超时/挂死）
        assert p99 < 30.0, f"P99 异常偏高（疑似超时/挂死）: {p99:.1f}s"
        # 护栏 3：账套 0 残留 —— 凡成功的必须都已删除
        assert deleted == ok, f"存在未清理的单据：成功 {ok} 张但只删除 {deleted} 张（污染风险！）"
        assert cleanup_fail == 0, f"有 {cleanup_fail} 张单据删除失败，可能残留账套"

        return {
            "form_id": self.FORM_ID,
            "n": n, "ok": ok, "fail": n - ok, "sr": sr,
            "p50": p50, "p95": p95, "p99": p99,
            "err_by_type": err_by_type,
            "deleted": deleted, "cleanup_fail": cleanup_fail,
        }
