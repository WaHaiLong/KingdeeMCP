"""
pytest 配置：集成 + 端到端测试需要真实金蝶服务器
没有配置环境变量时静默跳过
"""

import os
import pytest

# kingdee-mcp 使用账号密码登录（ValidateUser），连接配置统一认 KINGDEE_*/KD_* 两套前缀。
# 不再要求 KINGDEE_APP_ID / KINGDEE_APP_SEC（那是 kingdee-k3cloud 用 AppSecret 鉴权的旧约定）。
def _has_cfg(*names):
    return all(
        (os.getenv(f"KINGDEE_{n}") or os.getenv(f"KD_{n}"))
        for n in names
    )


HAS_KINGDEE_CONFIG = _has_cfg("SERVER_URL", "ACCT_ID", "USERNAME", "PASSWORD")


def _bootstrap_creds():
    """env-first 凭据引导（session 级，pytest 启动时执行）。

    若真实环境变量（KINGDEE_*/KD_*）缺配，从 ~/.workbuddy/mcp.json 的 kingdee server
    回退加载，使 e2e 既能『直接读环境变量』运行（解耦 mcp.json），
    又能在开发环境（凭据写在 mcp.json）下直接跑，无需手动 export。
    """
    if _has_cfg("SERVER_URL", "ACCT_ID", "USERNAME", "PASSWORD"):
        return
    import json
    p = os.path.expanduser("~/.workbuddy/mcp.json")
    try:
        with open(p, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        env = cfg.get("mcpServers", {}).get("kingdee", {}).get("env", {})
        for k, v in env.items():
            os.environ.setdefault(k, v)
    except Exception:
        pass


_bootstrap_creds()


def pytest_configure(config):
    config.addinivalue_line("markers", "e2e: 真实金蝶环境的端到端测试（需 KINGDEE_* 环境变量）")


def pytest_collection_modifyitems(config, items):
    """test_integration.py 与 tests/e2e/ 在无真实配置时跳过"""
    skip_reason = "需要真实金蝶服务器环境变量（KINGDEE_SERVER_URL 等），当前未配置"
    needs_real = ("test_integration", "tests/e2e", "tests\\e2e")
    for item in items:
        if any(key in item.nodeid for key in needs_real):
            if not HAS_KINGDEE_CONFIG:
                item.add_marker(pytest.mark.skip(reason=skip_reason))