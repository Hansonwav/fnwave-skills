"""CLI contracts and a loopback transfer with no installed FnWave dependency."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import threading
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/fnwave-sound-search/scripts"))
import fnwave_search as f


def invoke(capsys, *args):
    code = f.main(["similar", *args])
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def connection(monkeypatch):
    monkeypatch.setattr(f, "resolve_connection", lambda **_: {"baseUrl": "http://127.0.0.1:1", "token": "sample"})


@pytest.mark.parametrize("args,source,mode,host", [
    (["42"], "asset", "hybrid", None),
    (["42", "--mode", "dsp"], "asset", "dsp", None),
    (["--daw"], "daw", "hybrid", None),
    (["--daw", "reaper", "--mode", "dsp"], "daw", "dsp", "reaper"),
    (["--daw", "ableton"], "daw", "hybrid", "ableton"),
])
def test_routing_scores_and_scope(args, source, mode, host, capsys, monkeypatch, connection):
    def respond(url, **kw):
        parts = urlsplit(url)
        params = parse_qs(parts.query)
        assert params["databaseIds"] == ["5", "2"] and params["top"] == ["7"]
        if source == "asset" and mode == "hybrid":
            assert parts.path == "/sound-library/assets/42/similar" and kw.get("method", "GET") == "GET"
        else:
            assert parts.path == "/sound-library/similar/query" and kw["method"] == "POST"
            assert params["source"] == [source] and params["mode"] == [mode]
            assert params.get("host") == ([host] if host else None)
            assert params.get("assetId") == (["42"] if source == "asset" else None)
        row = dict(id=13, similarity_score=91, dsp_score=91, match_mode="dsp_match")
        if mode == "hybrid":
            row.update(semantic_score=0, structure_score=62.5, match_mode="hybrid_similar")
        return 200, {}, dict(source=source, mode=mode, query={"id": 42}, records=[row],
                             host=host, notice="dry source", index_coverage={"total": 23})
    monkeypatch.setattr(f, "_http_json", respond)
    code, result = invoke(capsys, *args, "--database-ids", "5", "2", "5", "--top", "7")
    assert code == 0 and result["source"] == source and result["mode"] == mode
    assert result["notice"] == "dry source" and result["index_coverage"]["total"] == 23
    assert result["candidates"][0]["scores"] == dict(
        final=91, dsp=91, semantic=0 if mode == "hybrid" else None,
        structure=62.5 if mode == "hybrid" else None)


def test_external_file_bytes_never_send_local_path(tmp_path, capsys):
    audio = tmp_path / "测试 reference.WAV"
    audio.write_bytes(b"RIFF" + b"\x00" * 50000)
    received = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, payload):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def do_GET(self):
            assert self.path == "/health"
            self.reply({"ok": True})

        def do_POST(self):
            received.append((self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
            self.reply(dict(source="file", mode="dsp", query={"duration": 4}, records=[]))

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            code, result = invoke(capsys, "--file", str(audio), "--mode", "dsp",
                                  "--url", f"http://127.0.0.1:{server.server_port}", "--token", "fixture")
        finally:
            server.shutdown()
            thread.join()
    assert code == 0 and result["seed"]["name"] == audio.name
    [(route, headers, raw)] = received
    assert raw == audio.read_bytes() and headers["Content-Type"] == "application/octet-stream"
    assert headers["Authorization"] == "Bearer fixture"
    assert parse_qs(urlsplit(route).query) == dict(top=["10"], source=["file"], mode=["dsp"], extension=[".wav"])


@pytest.mark.parametrize("args", [[], ["1", "--daw"], ["--file", "x.wav", "--daw"], ["1", "--file", "x.wav"]])
def test_exactly_one_input(args):
    with pytest.raises(SystemExit):
        f.build_parser().parse_args(["similar"] + args)


def test_invalid_inputs_never_contact_server(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(f, "resolve_connection", lambda **_: pytest.fail("invalid seed contacted App"))
    empty = tmp_path / "empty.wav"
    empty.touch()
    for args in (["0"], ["--file", str(empty)], ["--file", "notes.txt"], ["3", "--database-ids", "0"]):
        assert invoke(capsys, *args)[0] == 1


@pytest.mark.parametrize("status,data,code", [
    (403, {"detail": {"code": "agent_route_forbidden"}}, "similar_unsupported"),
    (409, {"detail": {"code": "SELECTION_CHANGED"}}, "similar_failed"),
    (200, {"source": "daw", "mode": "hybrid", "records": []}, "invalid_response"),
    (200, {"source": "daw", "mode": "dsp", "records": [{"id": 1, "dsp_score": 3}]}, "invalid_response"),
])
def test_no_silent_mode_or_host_fallback(status, data, code, monkeypatch, capsys, connection):
    calls = []
    def respond(url, **kwargs):
        calls.append(url)
        return status, {}, data
    monkeypatch.setattr(f, "_http_json", respond)
    exit_code, result = invoke(capsys, "--daw", "--mode", "dsp")
    assert exit_code == 1 and result["error"]["code"] == code and len(calls) == 1
