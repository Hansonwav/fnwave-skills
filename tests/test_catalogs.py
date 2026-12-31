"""Mock FnWave public routes. Nothing is inserted or opened in a running application."""
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit, parse_qs

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/fnwave-sound-search/scripts"))
import fnwave_catalog as c


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("FNWAVE_APP_URL","http://127.0.0.1:45210")
    monkeypatch.setenv("FNWAVE_APP_TOKEN","fixture-app")
    monkeypatch.setattr(c.tempfile,"gettempdir",lambda:str(tmp_path))
    state = {"host":"reaper","track":"g1","writes":[], "project":"C:/Test  Set/One.rpp",
             "receipt":"completed","revision":"r1"}
    def mock(url, *, method, token, body, revision, timeout):
        assert token == "fixture-app"
        path = urlsplit(url).path
        params = parse_qs(urlsplit(url).query)
        assert (method=="GET") == (body is None)
        if path == "/plugins/search":
            assert body["query"]=="EQ" and not body["includeHidden"] and body["host"]==state["host"]
            return 200,{},dict(pluginIds=["fx","other"],mode="lexical",degraded=False)
        if path == "/plugins":
            assert params == {"catalogOnly":["true"]}
            return 200,{},{"plugins":[dict(id=k,source="third-party",format="VST3",name=k) for k in ("other","fx")]}
        if path == c.LIVE+"/stock":
            assert params == {"refresh":["false"]}
            return 200,{},{"plugins":[]}
        if path == "/host-connections":
            return 200,{},{"selection":dict(productId=c.HOSTS[state["host"]],ready=True,instanceId="inst",
                                            stateToken="state",revision=state["revision"])}
        if path == c.PROJECTS:
            return 200,{},dict(projects=[dict(path=state["project"],name="One")])
        if path == c.PROJECTS+"/open":
            assert body["path"]==state["project"]
            state["writes"].append(body)
            return 200,{},dict(ok=True,method="system",path=body["path"])
        assert revision==state["revision"]
        if path == "/plugins/target":
            assert params["pluginId"]==["fx"]
            return 200,{},dict(bridgeSession="s",projectInstance="p",trackGuid=state["track"],trackName="SFX",kind=state.get("kind","track"))
        assert path == "/plugins/import"
        assert body["target"]["trackGuid"]=="g1" and body["pluginIds"]==["fx"]
        state["writes"].append(body)
        if state["receipt"]=="timeout":
            raise c.Error("connection_failed","timeout")
        return 200,{},dict(status=state["receipt"],requestId=body["requestId"],
                           items=[dict(pluginId="fx",status="inserted")])
    monkeypatch.setattr(c,"_http_json",mock)
    return state


def invoke(capsys, *argv):
    code=c.main(list(argv))
    raw=capsys.readouterr().out
    assert "fixture-app" not in raw
    out=json.loads(raw)
    assert code == (0 if out["ok"] else 1)
    return out


def test_bridge_not_used_for_catalog(monkeypatch,capsys):
    monkeypatch.delenv("FNWAVE_APP_TOKEN",raising=False)
    monkeypatch.setenv("FNWAVE_API_TOKEN","fixture-app")
    monkeypatch.setattr(c,"_http_json",lambda *a,**kw: pytest.fail("must not call the bridge"))
    assert invoke(capsys,"projects")["error"]["code"]=="desktop_required"


@pytest.mark.parametrize("host",["reaper","ableton"])
def test_plugin_search_and_host_specific_import(app,capsys,host):
    app["host"]=host
    results=invoke(capsys,"plugins","--host",host,"-q","EQ","--fast")
    assert [p["id"] for p in results["plugins"]]==["fx","other"]
    args=("plugin-import","--host",host,"fx")
    if host == "ableton":
        assert invoke(capsys,*args)["error"]["code"]=="desktop_required" and not app["writes"]
        return
    plan=invoke(capsys,*args)
    assert plan["status"]=="preview" and not app["writes"]
    confirm=(*args,"--confirm",plan["requestId"])
    assert invoke(capsys,*confirm)["status"]=="inserted"
    assert not invoke(capsys,*confirm)["ok"]
    assert len(app["writes"])==1


@pytest.mark.parametrize("field,value",[("track","g2"),("revision","r2"),("host","ableton")])
def test_changed_target_blocks_load(app,capsys,field,value):
    args=("plugin-import","--host","reaper","fx")
    key=invoke(capsys,*args)["requestId"]
    app[field]=value
    assert not invoke(capsys,*args,"--confirm",key)["ok"]
    assert not app["writes"]


@pytest.mark.parametrize("outcome",["unknown","failed","partial","timeout"])
def test_bad_receipt_not_success(app,capsys,outcome):
    args=("plugin-import","--host","reaper","fx")
    key=invoke(capsys,*args)["requestId"]
    app["receipt"]=outcome
    assert not invoke(capsys,*args,"--confirm",key)["ok"]
    assert len(app["writes"])==1


def test_project_open_only_exact_path(app,capsys):
    match=invoke(capsys,"projects","-q","One")["projects"][0]
    assert not invoke(capsys,"project-open","C:/unlisted.rpp")["ok"]
    args=("project-open",match["path"])
    key=invoke(capsys,*args)["requestId"]
    assert not app["writes"]
    assert invoke(capsys,*args,"--confirm",key)["status"]=="sent_to_system"
    assert len(app["writes"])==1


@pytest.mark.parametrize("kind",["new-track","item",None])
def test_only_requested_track(app,capsys,kind):
    app["kind"]=kind
    result=invoke(capsys,"plugin-import","--host","reaper","fx")
    assert result["error"]["code"]=="target_kind_mismatch" and not app["writes"]


def test_pending_live_project_keeps_receipt(monkeypatch,app,capsys):
    app["project"]="D:/Set.als"
    args=("project-open",app["project"])
    key=invoke(capsys,*args)["requestId"]
    def live(url,**kw):
        if url.endswith("/open"):
            app["writes"].append(kw["body"])
            return 200,{},dict(ok=False,path=app["project"],requestId=key,openState="pending")
        if "open-status" in url:
            return 200,{},dict(ok=True,path=app["project"],requestId=str(c.uuid.UUID(key)),openState="confirmed")
        return 200,{},dict(projects=[dict(path=app["project"])])
    monkeypatch.setattr(c,"_http_json",live)
    assert invoke(capsys,*args,"--confirm",key)["status"]=="pending"
    assert invoke(capsys,"project-status",key)["openState"]=="confirmed"
    assert len(app["writes"])==1
