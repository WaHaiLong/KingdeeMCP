"""_login() / ValidateUser 登录的离线单元测试（MockTransport，无需金蝶服务器）。"""

import json

import httpx
import pytest

from kingdee_mcp import server


@pytest.fixture
def login_env(monkeypatch):
    """装配一个假的 ValidateUser 端点，返回 (calls, set_response)。"""
    calls = []
    state = {"status": 200, "body": {}, "headers": {}}

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = state["body"]
        content = body if isinstance(body, (bytes, str)) else json.dumps(body)
        return httpx.Response(state["status"], content=content, headers=state["headers"])

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(server.httpx, "AsyncHTTPTransport", lambda **kwargs: transport)
    monkeypatch.setattr(server, "SERVER_URL", "https://kingdee.invalid/k3cloud/")
    monkeypatch.setattr(server, "ACCT_ID", "acct")
    monkeypatch.setattr(server, "USERNAME", "user")
    monkeypatch.setattr(server, "PASSWORD", "pw")
    monkeypatch.setattr(server, "_session_id", None)

    def set_response(body, status=200, headers=None):
        state.update(body=body, status=status, headers=headers or {})

    return calls, set_response


@pytest.mark.parametrize(
    "configured",
    [
        "https://kingdee.invalid/k3cloud/",
        "https://kingdee.invalid/k3cloud",
        "https://kingdee.invalid/K3Cloud/",
        "https://kingdee.invalid",
        "https://kingdee.invalid/",
        " https://kingdee.invalid/k3cloud/ ",
    ],
)
def test_url_always_under_k3cloud(monkeypatch, configured):
    monkeypatch.setattr(server, "SERVER_URL", configured)
    url = server._url("login_user")
    assert url.lower() == (
        "https://kingdee.invalid/k3cloud/"
        "kingdee.bos.webapi.servicesstub.authservice.validateuser.common.kdsvc"
    )


async def test_login_success_kdsvc_session(login_env):
    calls, set_response = login_env
    set_response({"LoginResultType": 1, "KDSVCSessionId": "sid-123"})
    assert await server._login() == "sid-123"
    assert server._session_id == "sid-123"
    req = calls[0]
    assert str(req.url).endswith("/k3cloud/Kingdee.BOS.WebApi.ServicesStub.AuthService.ValidateUser.common.kdsvc")
    assert json.loads(req.content) == {"parameters": ["acct", "user", "pw", server.LCID]}


async def test_login_success_when_server_url_lacks_k3cloud(login_env, monkeypatch):
    calls, set_response = login_env
    monkeypatch.setattr(server, "SERVER_URL", "https://kingdee.invalid")
    set_response({"LoginResultType": 1, "KDSVCSessionId": "sid-1"})
    assert await server._login() == "sid-1"
    assert "/k3cloud/Kingdee.BOS.WebApi" in str(calls[0].url)


async def test_login_accepts_is_success_by_api(login_env):
    _, set_response = login_env
    set_response({"LoginResultType": -5, "IsSuccessByAPI": True, "KDSVCSessionId": "sid-5"})
    assert await server._login() == "sid-5"


async def test_login_session_from_context(login_env):
    _, set_response = login_env
    set_response({"LoginResultType": 1, "KDSVCSessionId": None, "Context": {"SessionId": "ctx-sid"}})
    assert await server._login() == "ctx-sid"


async def test_login_session_from_cookie(login_env):
    _, set_response = login_env
    set_response(
        {"LoginResultType": 1},
        headers={"Set-Cookie": "kdservice-sessionid=cookie-sid; path=/"},
    )
    assert await server._login() == "cookie-sid"


async def test_login_missing_session_is_clear_error(login_env):
    _, set_response = login_env
    set_response({"LoginResultType": 1})
    with pytest.raises(RuntimeError, match="SessionId"):
        await server._login()
    assert server._session_id is None


async def test_login_failure_reports_message_and_type(login_env):
    _, set_response = login_env
    set_response({"LoginResultType": 0, "IsSuccessByAPI": False, "Message": "用户名或密码错误"})
    with pytest.raises(RuntimeError, match=r"LoginResultType=0.*用户名或密码错误"):
        await server._login()


async def test_login_non_dict_response(login_env):
    _, set_response = login_env
    set_response([1, 2, 3])
    with pytest.raises(RuntimeError, match="响应格式异常"):
        await server._login()


async def test_login_requires_password(monkeypatch):
    monkeypatch.setattr(server, "PASSWORD", "")
    with pytest.raises(RuntimeError, match="KINGDEE_PASSWORD"):
        await server._login()
