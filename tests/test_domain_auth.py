"""AD 域账号（金蝶「域用户身份」）适配单测 —— Issue #41。

覆盖：
1. _normalize_username 按金蝶官方规则的拼接行为；
2. _login() 在 domain 模式下确实把规范化后的用户名传给 ValidateUser；
3. password 模式零回归（即使配了 KINGDEE_DOMAIN 也不拼接）；
4. LCID 使用运行时解析值而非模块级全局值。
"""
import pytest

from kingdee_mcp.server import _normalize_username


@pytest.mark.parametrize(
    "user, domain, mode, expected",
    [
        # password 模式：原样返回，零回归
        ("zhangsan", "CONTOSO", "password", "zhangsan"),
        ("zhangsan", "", "password", "zhangsan"),
        # domain 模式 + 域名：拼成 DOMAIN\user
        ("zhangsan", "CONTOSO", "domain", "CONTOSO\\zhangsan"),
        # domain 模式，用户已按 K3Cloud「域用户」字段填好：原样返回
        ("CONTOSO\\zhangsan", "CONTOSO", "domain", "CONTOSO\\zhangsan"),
        ("zhangsan@CONTOSO", "CONTOSO", "domain", "zhangsan@CONTOSO"),
        ("CONTOSO/zhangsan", "CONTOSO", "domain", "CONTOSO/zhangsan"),
        # domain 模式但无域名（应用服务器在域，可省略）：原样返回
        ("zhangsan", "", "domain", "zhangsan"),
        # 空用户名不处理
        ("", "CONTOSO", "domain", ""),
    ],
)
def test_normalize_username(user, domain, mode, expected):
    assert _normalize_username(user, domain, mode) == expected


class _FakeResponse:
    def raise_for_status(self):
        pass

    def json(self):
        return {"LoginResultType": 1, "KDSVCSessionId": "fake-session-id"}


class _FakeAsyncClient:
    captured = {}

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def post(self, url, json=None, headers=None):
        _FakeAsyncClient.captured = {"url": url, "json": json, "headers": headers}
        return _FakeResponse()


@pytest.fixture
def login_env(monkeypatch):
    """给 _login() 准备一套不依赖真实 ERP 的凭据。"""
    for key, value in {
        "KINGDEE_SERVER_URL": "http://fake/k3cloud/",
        "KINGDEE_ACCT_ID": "fake-acct",
        "KINGDEE_USERNAME": "zhangsan",
        "KINGDEE_PASSWORD": "fake-password",
        "KINGDEE_LCID": "2052",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("kingdee_mcp.server.httpx.AsyncClient", _FakeAsyncClient)
    _FakeAsyncClient.captured = {}
    return _FakeAsyncClient.captured


@pytest.mark.asyncio
async def test_login_domain_mode_sends_domain_user(login_env, monkeypatch):
    monkeypatch.setenv("KINGDEE_AUTH_MODE", "domain")
    monkeypatch.setenv("KINGDEE_DOMAIN", "CONTOSO")

    import kingdee_mcp.server as srv

    sid = await srv._login()

    assert sid == "fake-session-id"
    params = _FakeAsyncClient.captured["json"]["parameters"]
    assert params[0] == "fake-acct"
    assert params[1] == "CONTOSO\\zhangsan", "domain 模式应把用户名拼成 DOMAIN\\user"
    assert params[2] == "fake-password"
    assert params[3] == 2052, "应使用运行时解析的 _lcid，而非模块级 LCID"


@pytest.mark.asyncio
async def test_login_password_mode_keeps_username(login_env, monkeypatch):
    """即使误配了 KINGDEE_DOMAIN，password 模式也不能拼接用户名。"""
    monkeypatch.setenv("KINGDEE_AUTH_MODE", "password")
    monkeypatch.setenv("KINGDEE_DOMAIN", "CONTOSO")

    import kingdee_mcp.server as srv

    await srv._login()

    params = _FakeAsyncClient.captured["json"]["parameters"]
    assert params[1] == "zhangsan"


@pytest.mark.asyncio
async def test_login_domain_mode_respects_lcid(login_env, monkeypatch):
    monkeypatch.setenv("KINGDEE_AUTH_MODE", "domain")
    monkeypatch.setenv("KINGDEE_DOMAIN", "")
    monkeypatch.setenv("KINGDEE_LCID", "1033")

    import kingdee_mcp.server as srv

    await srv._login()

    params = _FakeAsyncClient.captured["json"]["parameters"]
    assert params[1] == "zhangsan"
    assert params[3] == 1033
