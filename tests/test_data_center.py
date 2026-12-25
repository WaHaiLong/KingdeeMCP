"""管理中心账套列表与创建：不连真实金蝶，只验证请求形状和失败分支。"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from kingdee_mcp.server import (
    CreateDataCenterInput,
    DataCenterNumberInput,
    DataCenterRefInput,
    DeleteDataCenterInput,
    EmptyMcInput,
    ListDataCentersInput,
    RestoreDataCenterInput,
    kingdee_create_data_center,
    kingdee_delete_data_center,
    kingdee_get_data_center_by_number,
    kingdee_get_log_db_info,
    kingdee_list_business_data_center_info,
    kingdee_list_data_centers,
    kingdee_restore_data_center,
)


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        if isinstance(self._payload, str):
            return json.loads(self._payload)
        return self._payload


class _FakeClient:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def get(self, url):
        self.calls.append(("GET", url, None))
        return _FakeResponse("")

    async def post(self, url, json=None):
        self.calls.append(("POST", url, json))
        return _FakeResponse(self.handler(url, json))


def _install_client(monkeypatch, handler):
    holder = {}

    def factory(*args, **kwargs):
        client = _FakeClient(handler)
        holder["client"] = client
        return client

    monkeypatch.setattr("kingdee_mcp.server._mc_client", factory)
    return holder


@pytest.mark.asyncio
async def test_list_data_centers_returns_public_fields(monkeypatch):
    def handler(url, payload):
        if url.endswith("GetDataCenterList.common.kdsvc"):
            return [{
                "Id": "abc",
                "Number": "001",
                "Name": "Demo",
                "AcctType": "标准",
                "DBType": 3,
                "DBPassword": "should-not-leak",
            }]
        return {}

    _install_client(monkeypatch, handler)
    result = json.loads(await kingdee_list_data_centers(ListDataCentersInput()))
    assert result["count"] == 1
    assert result["data_centers"][0]["number"] == "001"
    assert result["data_centers"][0]["id"] == "abc"
    assert "should-not-leak" not in json.dumps(result)
    assert "DBPassword" not in json.dumps(result)


@pytest.mark.asyncio
async def test_create_requires_mc_password(monkeypatch):
    monkeypatch.delenv("KINGDEE_MC_PASSWORD", raising=False)
    monkeypatch.setenv("KINGDEE_MC_DBA_PASSWORD", "dba")
    monkeypatch.setenv("MCP_SQLSERVER_USER", "k3cloud")
    monkeypatch.setenv("MCP_SQLSERVER_PASSWORD", "db")

    def handler(url, payload):
        raise AssertionError("missing password must not call management center")

    holder = _install_client(monkeypatch, handler)
    result = json.loads(await kingdee_create_data_center(CreateDataCenterInput(number="002", name="MCP")))
    text = json.dumps(result, ensure_ascii=False)
    assert "KINGDEE_MC_PASSWORD" in text
    assert holder.get("client") is None or holder["client"].calls == []


@pytest.mark.asyncio
async def test_create_posts_wizard_steps_and_resets_timezone(monkeypatch):
    monkeypatch.setenv("KINGDEE_MC_PASSWORD", "mc-secret")
    monkeypatch.setenv("KINGDEE_MC_DBA_PASSWORD", "dba-secret")
    monkeypatch.setenv("MCP_SQLSERVER_USER", "k3cloud")
    monkeypatch.setenv("MCP_SQLSERVER_PASSWORD", "db-secret")
    seen = {"finish": False, "timezone": None, "login_password": None}

    def handler(url, payload):
        params = (payload or {}).get("parameters") or []
        if url.endswith("ValidateLoginInfo.common.kdsvc"):
            seen["login_password"] = params[1]["Password"]
            assert params[1]["AcctID"] == "999"
            return {"LoginResultType": 1}
        if url.endswith("GetDataCenterList.common.kdsvc"):
            if seen["finish"]:
                return [{"Id": "new", "Number": "002", "Name": "MCP", "AcctType": "标准", "DBType": 3}]
            return [{"Id": "abc", "Number": "001", "Name": "Demo", "AcctType": "标准", "DBType": 3}]
        if url.endswith("DynamicFormService.Call.common.kdsvc"):
            if params[0] == "FormMetaDataService":
                return {"pageId": "page-1", "serviceName": "service500"}
            method = params[2]
            args = params[3]
            if method == "LoadData":
                return [{"actionname": "UpdateControlStates", "params": []}]
            if method == "ButtonClick" and args[0] == "FNext":
                assert args[2][1]["Key"] == "FDatabaseserver"
                assert args[2][0] == {}
                return [{"actionname": "UpdateControlStates", "params": [{"key": "FSYSTIMEZONE", "value": ["tz", "1006_SYS"]}]}]
            if method == "UpdateValue" and args[0] == "FSysTimeZone":
                seen["timezone"] = args[1]
                return [{"actionname": "UpdateControlStates", "params": []}]
            if method == "UpdateValue":
                return [{"actionname": "UpdateControlStates", "params": []}]
            if method == "ButtonClick" and args[0] == "FFinish":
                assert all(item.get("Key") != "FSysTimeZone" for item in args[2][1:])
                return [{"actionname": "showConfirm", "params": [{"id": "c1", "msg": "确定要创建该数据中心吗？"}]}]
            if method == "AfterConfirm":
                seen["finish"] = True
                return [{"actionname": "ShowMessage", "params": [{"msg": "创建成功"}]}]
        return {}

    _install_client(monkeypatch, handler)
    result = json.loads(await kingdee_create_data_center(CreateDataCenterInput(number="002", name="MCP")))
    dumped = json.dumps(result, ensure_ascii=False)
    assert result["success"] is True
    assert result["id"] == "new"
    assert seen["timezone"] == "1078_SYS"
    assert seen["login_password"] == "mc-secret"
    assert "mc-secret" not in dumped
    assert "dba-secret" not in dumped
    assert "db-secret" not in dumped


@pytest.mark.asyncio
async def test_get_data_center_by_number_hides_nothing_secret(monkeypatch):
    def handler(url, payload):
        if url.endswith("GetDataCenterByNumber.common.kdsvc"):
            assert payload["parameters"] == ["001"]
            return {"Id": "abc", "Number": "001", "Name": "Demo", "AcctType": "10", "DBType": 3, "Password": "leak"}
        return {}

    _install_client(monkeypatch, handler)
    result = json.loads(await kingdee_get_data_center_by_number(DataCenterNumberInput(number="001")))
    assert result["data_center"]["number"] == "001"
    assert "leak" not in json.dumps(result)


@pytest.mark.asyncio
async def test_log_db_and_business_info_strip_passwords(monkeypatch):
    def handler(url, payload):
        if url.endswith("GetDataCenterList.common.kdsvc"):
            return [{"Id": "abc", "Number": "001", "Name": "Demo", "AcctType": "10", "DBType": 3}]
        if url.endswith("GetLogDbInfoByDataCenterId.common.kdsvc"):
            return {"DatabaseEntity": "AISLog", "ServerInstance": "localhost", "User": "k3cloud", "Password": "log-secret", "DBAPassword": "dba-secret"}
        if url.endswith("GetBusinessDataCenterInfoList.common.kdsvc"):
            return [{"DataCenterID": "abc", "DataCenterNumber": "001", "DatabaseEntity": "AIS", "ServerInstance": "localhost", "User": "k3cloud", "Password": "biz-secret", "DBAPassword": "dba-secret", "AcctType": "10"}]
        return {}

    _install_client(monkeypatch, handler)
    log_info = json.loads(await kingdee_get_log_db_info(DataCenterRefInput(number="001")))
    biz = json.loads(await kingdee_list_business_data_center_info(EmptyMcInput()))
    dumped = json.dumps({"log": log_info, "biz": biz})
    assert log_info["log_db"]["DatabaseEntity"] == "AISLog"
    assert biz["data_centers"][0]["database_name"] == "AIS"
    assert "log-secret" not in dumped
    assert "biz-secret" not in dumped
    assert "dba-secret" not in dumped


@pytest.mark.asyncio
async def test_delete_and_restore_require_confirmation(monkeypatch):
    def handler(url, payload):
        if url.endswith("GetDataCenterList.common.kdsvc"):
            return [{"Id": "abc", "Number": "001", "Name": "Demo", "AcctType": "10", "DBType": 3}]
        raise AssertionError("unconfirmed destructive call must not open a form")

    _install_client(monkeypatch, handler)
    deleted = json.loads(await kingdee_delete_data_center(DeleteDataCenterInput(number="001")))
    restored = json.loads(await kingdee_restore_data_center(RestoreDataCenterInput(
        backup_file=r"C:\KingdeeBackup\demo.bak", number="001", name="Demo",
    )))
    assert deleted["success"] is False
    assert "confirm_delete" in deleted["error"]
    assert restored["success"] is False
    assert "confirm_restore" in restored["error"]
