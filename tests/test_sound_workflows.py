"""Regression cases for the local client. No FnWave process is required."""
import json
from pathlib import Path
import sys
import urllib.parse

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/fnwave-sound-search/scripts"))
import fnwave_search as f


@pytest.fixture
def calls(monkeypatch):
    requests = []
    monkeypatch.setattr(f, "resolve_connection", lambda **_: {"baseUrl": "http://127.0.0.1:1", "token": "fixture"})

    def use(responder):
        def mock(url, **kwargs):
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            requests.append(params)
            return responder(params)
        monkeypatch.setattr(f, "_http_json", mock)
        return requests
    return use


def reply(ids, smart=True, **options):
    return 200, {}, dict({"records": [{"id": i, "search_score": i} for i in ids],
                          "smart": smart, "refining": False}, **options)


def cli(capsys, *argv):
    code = f.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_total_failure_json_markdown_and_batch(calls, capsys):
    calls(lambda _: (403, {}, {"detail": "denied"}))
    for spec in (["search", "-q", "door"], ["batch", "--spec-json", '[{"query":"door"}]']):
        code, res = cli(capsys, *spec)
        assert code == 1 and not res["ok"] and res["status"] == "failed"
    assert f.main(["search", "-q", "door", "--format", "markdown"]) == 1
    assert "search_http_error" in capsys.readouterr().out


def test_fallback_never_manufactures_agreement(calls, capsys):
    calls(lambda _: reply([12], False))
    rc, res = cli(capsys, "search", "-q", "door")
    assert rc == 0 and res["status"] == "partial"
    assert res["errors"][0]["error"]["code"] == "smart_unavailable"
    assert res["candidates"][0]["channels_hit"] == ["ordinary"]


def test_no_results_is_success(calls, capsys):
    calls(lambda _: reply([]))
    assert cli(capsys, "search", "-s", "door")[1]["status"] == "no_matches"


def test_refining_never_enters_results(calls, capsys, monkeypatch):
    now = [0.]
    monkeypatch.setattr(f.time, "monotonic", lambda: now[0])
    def pending(_):
        now[0] += 6
        return reply([1], refining=True, refinement_token="A")
    calls(pending)
    code, res = cli(capsys, "search", "-s", "door", "--timeout", "5")
    assert code == 1 and res["candidates"] == []
    assert res["errors"][0]["error"]["code"] == "refinement_timeout"


def test_snapshot_retry_bounded(calls, capsys):
    requests = calls(lambda p: (409, {}, {}) if "refinementToken" in p else
                     reply([4], refining=True, refinement_token="x"))
    assert cli(capsys, "search", "-s", "slam")[0] == 1
    assert len(requests) == 4


def test_percent_follows_snapshot_cursor(calls, capsys):
    def page(p):
        if "cursor" in p:
            return reply(range(21, 41), False, total=600)
        return reply(range(1, 21), False, total=600, next_cursor="next")
    requests = calls(page)
    _, res = cli(capsys, "search", "-q", "door", "--no-primary-smart", "--ordinary-percent", "5")
    assert [r["id"] for r in res["candidates"]] == list(range(1, 31))
    assert requests[0]["snapshot"] == ["true"] and requests[1]["cursor"] == ["next"]


@pytest.mark.parametrize("ordinary,smart,expected", [(0,30,15),(20,0,15),(2,30,15),(2,2,4)])
def test_bidirectional_backfill(calls, capsys, ordinary, smart, expected):
    calls(lambda p: reply(range(100, 100+smart)) if p["smart"] == ["true"] else reply(range(1, 1+ordinary), False))
    _, res = cli(capsys, "search", "-q", "door")
    assert len(set(c["id"] for c in res["candidates"])) == expected


def test_ranks_paths_coverage_and_scope(calls, capsys):
    path = "D:/My  Library/" + "longfolder/" * 32 + "two  spaces.wav"
    def page(p):
        assert p["databaseIds"] == ["2","7"] and p["folderPrefix"] == ["D:/My  Library"]
        assert json.loads(p["filters"][0]) == {"duration":{"max":0.5}}
        return reply([], records=[{"id":42, "name":"two  spaces.wav", "path":path, "search_score":72,
                                   "semantic_score":0, "personalized_rank":1, "duration":0.4999},
                                  {"id":3,"search_score":95}], index_coverage={"incomplete":True})
    calls(page)
    args = ("search", "-s", "sci-fi UI beep", "--filters", '{"duration":{"max":0.5}}',
            "--database-ids","2","7","--folder-prefix","D:/My  Library")
    _, result = cli(capsys,*args)
    item = result["candidates"][0]
    assert item["id"] == 42 and item["path"] == path and item["name"] == "two  spaces.wav"
    assert item["duration"] == 0.4999 and item["scores"]["semantic"] == 0
    assert item["app_ranks"] == {"smart":1} and result["runs"][0]["index_coverage"]["incomplete"]
    assert "path" not in cli(capsys,*args,"--compact")[1]["candidates"][0]


def test_late_overlap_and_disabled_channel(calls, capsys):
    requests = calls(lambda p: reply(range(1,16)) if p["smart"]==["true"] else reply([15],False))
    _, result = cli(capsys,"search","-q","x")
    assert result["candidates"][0]["app_ranks"] == {"ordinary":1,"smart":15}
    requests.clear()
    _, result = cli(capsys,"search","-q","x","--smart-top","0")
    assert len(requests)==1 and result["candidates"][0]["channels_hit"] == ["ordinary"]


@pytest.mark.parametrize("value", ['"slam"', '[1,"slam"]', 'true'])
def test_invalid_slot_before_any_query(calls, capsys, value):
    requests = calls(lambda _: reply([1]))
    spec = '[{"query":"ok"},{"smart_queries":'+value+'}]'
    assert cli(capsys,"batch","--spec-json",spec)[0]==1 and not requests


@pytest.mark.parametrize("url", ["https://example.org:443", "http://host@127.0.0.1:8", "http://127.0.0.1:3/redir"])
def test_nonlocal_or_ambiguous_origin_rejected(url):
    with pytest.raises(f.FnWaveBridgeError):
        f.loopback_url(url)


def test_numeric_filters_exclude_unknown_and_retain_ranks(calls,capsys):
    calls(lambda _:reply([],records=[{"id":1,"duration":.501},{"id":2},{"id":3,"duration":.5}]))
    _,res=cli(capsys,"search","-s","UI beep","--filters",'{"duration":{"max":0.5}}')
    assert res["status"]=="partial"
    assert [(c["id"],c["app_ranks"]["smart"]) for c in res["candidates"]]==[(3,3)]
