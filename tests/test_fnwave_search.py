# -*- coding: utf-8 -*-
"""Unit and mock-HTTP integration tests for FnWave Skills fnwave_search.py."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import threading
import urllib.parse

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "skills" / "fnwave-sound-search" / "scripts" / "fnwave_search.py"
_SPEC = importlib.util.spec_from_file_location("fnwave_search", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
fnwave_search = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(fnwave_search)


def _rec(asset_id: int, score: float, *, name: str | None = None, semantic: float | None = None) -> dict:
    row = {
        "id": asset_id,
        "database_id": 1,
        "name": name or f"SFX_{asset_id:03d}.wav",
        "path": f"D:/SFX/SFX_{asset_id:03d}.wav",
        "folder": "D:/SFX",
        "extension": ".wav",
        "duration": 1.25,
        "sample_rate": 48000,
        "channels": 2,
        "bit_depth": 24,
        "summary": f"Summary {asset_id}",
        "search_score": score,
        "lexical_score": score,
        "table_metadata": {
            "ucsCatid": "DOORMetl",
            "ucsCategory": "DOORS",
            "ucsSubcategory": "METAL",
            "description": f"Metal door impact {asset_id}\x00\x07",
            "tags": "door, metal",
        },
    }
    if semantic is not None:
        row["smart_search_score"] = score
        row["semantic_score"] = semantic
    return row


def test_fuse_top_5_ordinary_and_top_10_smart_with_overlap_backfill() -> None:
    # Ordinary returns 8 items (IDs 1..8); Top 5 are 1..5.
    ordinary_runs = [
        {
            "ok": True,
            "query": "metal door",
            "mode": "ordinary",
            "total": 80,
            "records": [_rec(i, 95.0 - i) for i in range(1, 9)],
        }
    ]
    # Two smart searches overlap on IDs 1, 2 (from ordinary Top 5) and cover IDs 10..25.
    smart_runs = [
        {
            "ok": True,
            "query": "heavy sci-fi metal door close",
            "mode": "smart",
            "total": 20,
            "records": [
                _rec(1, 98.0, semantic=92.0),
                _rec(10, 96.0, semantic=91.0),
                _rec(11, 94.0, semantic=90.0),
                _rec(12, 92.0, semantic=88.0),
                _rec(13, 90.0, semantic=86.0),
                _rec(14, 88.0, semantic=84.0),
                _rec(15, 86.0, semantic=82.0),
            ],
        },
        {
            "ok": True,
            "query": "industrial bulkhead slam",
            "mode": "smart",
            "total": 20,
            "records": [
                _rec(2, 97.0, semantic=93.0),
                _rec(10, 91.0, semantic=87.0),  # duplicate smart hit (lower score -> keeps 96.0 + records both queries)
                _rec(16, 85.0, semantic=80.0),
                _rec(17, 84.0, semantic=79.0),
                _rec(18, 83.0, semantic=78.0),
                _rec(19, 82.0, semantic=77.0),
                _rec(20, 81.0, semantic=76.0),
            ],
        },
    ]

    fused = fnwave_search.fuse_ordinary_and_smart_candidates(
        ordinary_runs,
        smart_runs,
        ordinary_top=5,
        smart_top=10,
        backfill=True,
    )
    candidates = fused["candidates"]
    summary = fused["summary"]
    assert summary["total_candidates"] == 15
    assert summary["ordinary_selected"] == 5
    assert summary["smart_unique_added"] == 10
    assert summary["dual_channel_overlaps"] == 2
    assert len({c["id"] for c in candidates}) == 15

    by_id = {c["id"]: c for c in candidates}
    assert by_id[1]["channels_hit"] == ["ordinary", "smart"]
    assert by_id[2]["channels_hit"] == ["ordinary", "smart"]
    # Highest-scoring assets rank at the top (98.0 and 97.0 here, both dual-hit).
    assert [candidates[0]["id"], candidates[1]["id"]] == [1, 2]
    # Asset 10 matched both smart queries and preserved highest score + both provenance entries.
    assert by_id[10]["scores"]["smart"] == 96.0
    assert len(by_id[10]["matched_queries"]) == 2
    # Control chars stripped from description.
    assert "\x00" not in by_id[1]["description"]
    assert "\x07" not in by_id[1]["description"]


def test_fuse_no_backfill_and_ordinary_percent() -> None:
    ordinary_runs = [
        {
            "ok": True,
            "query": "boom",
            "mode": "ordinary",
            "total": 40,
            "records": [_rec(i, 90.0 - i) for i in range(1, 11)],
        }
    ]
    smart_runs = [
        {
            "ok": True,
            "query": "cinematic boom",
            "mode": "smart",
            "total": 15,
            "records": [_rec(1, 95.0, semantic=90.0)] + [_rec(i, 89.0 - i, semantic=80.0) for i in range(20, 32)],
        }
    ]
    # 5% of 40 = 2 ordinary items; with backfill=False and 1 overlap in Smart Top 10 -> 2 + 9 = 11 items.
    fused = fnwave_search.fuse_ordinary_and_smart_candidates(
        ordinary_runs,
        smart_runs,
        ordinary_top=5,
        ordinary_percent=5.0,
        smart_top=10,
        backfill=False,
    )
    assert fused["summary"]["ordinary_selected"] == 2
    assert fused["summary"]["dual_channel_overlaps"] == 1
    assert fused["summary"]["total_candidates"] == 11


def test_live_http_refining_poll_retry_and_discovery(tmp_path: Path) -> None:
    lock = threading.Lock()
    state = {"smart_calls": {}, "rate_limited_once": False}
    expected_token = "agent-test-token-abcdef123456"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: dict, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/health":
                self._send_json(200, {"ok": True})
                return
            if self.headers.get("Authorization") != f"Bearer {expected_token}":
                self._send_json(401, {"detail": "bad token"})
                return
            if parsed.path == "/sound-library/databases":
                self._send_json(200, {"databases": [{"id": 1, "name": "Main", "asset_count": 100, "online_count": 100}]})
                return
            if parsed.path == "/sound-library/search":
                qs = urllib.parse.parse_qs(parsed.query)
                q = qs.get("q", [""])[0]
                is_smart = qs.get("smart", ["false"])[0] == "true"
                ref_tok = qs.get("refinementToken", [None])[0]
                if not is_smart:
                    assert qs.get("snapshot", ["false"])[0] == "false"
                    self._send_json(
                        200,
                        {
                            "records": [_rec(i, 92.0 - i) for i in range(1, 8)],
                            "total": 7,
                            "smart": False,
                            "refining": False,
                            "query": q,
                            "warning": "",
                            "expansion": None,
                            "next_cursor": None,
                        },
                    )
                    return

                with lock:
                    if not state["rate_limited_once"]:
                        state["rate_limited_once"] = True
                        self._send_json(429, {"detail": {"code": "agent_concurrency_limited"}}, {"Retry-After": "0.05"})
                        return
                    count = state["smart_calls"].get(q, 0) + 1
                    state["smart_calls"][q] = count

                if count == 1:
                    self._send_json(
                        200,
                        {
                            "records": [_rec(999, 50.0)],
                            "total": 1,
                            "smart": False,
                            "refining": True,
                            "refinement_token": f"tok-{q}",
                            "workflow_pending": ["query_expansion"],
                            "query": q,
                            "warning": "",
                            "expansion": None,
                            "next_cursor": None,
                        },
                    )
                    return

                assert ref_tok == f"tok-{q}"
                base_id = 100 if "angle_a" in q else 200
                self._send_json(
                    200,
                    {
                        "records": [_rec(base_id + i, 96.0 - i, semantic=90.0 - i) for i in range(1, 9)],
                        "total": 8,
                        "smart": True,
                        "refining": False,
                        "query": q,
                        "warning": "",
                        "expansion": {"english_query": q},
                        "next_cursor": None,
                    },
                )
                return
            self._send_json(404, {"detail": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        bridge_file = tmp_path / "agent-bridge.json"
        bridge_file.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "active": {
                        "instanceId": "live-1",
                        "pid": 12345,
                        "port": port,
                        "baseUrl": f"http://127.0.0.1:{port}",
                        "token": expected_token,
                        "mode": "dev",
                        "appVersion": "0.2.0",
                        "maxConcurrent": 3,
                    },
                    "instances": [],
                }
            ),
            encoding="utf-8",
        )
        conn = fnwave_search.resolve_connection(discovery_file=bridge_file)
        assert conn["baseUrl"] == f"http://127.0.0.1:{port}"

        res = fnwave_search.execute_slot_search(
            conn,
            ordinary_queries=["door"],
            smart_queries=["angle_a door slam", "angle_b hydraulic latch"],
            ordinary_top=5,
            smart_top=10,
            backfill=True,
            workers=3,
        )
        assert res["ok"] is True
        assert res["summary"]["total_candidates"] == 15
        assert res["summary"]["ordinary_selected"] == 5
        assert res["summary"]["smart_unique_added"] == 10
        # Provisional record 999 from refining=true MUST NOT appear in final shortlist.
        assert all(c["id"] != 999 for c in res["candidates"])
        # Both smart runs polled at least twice until refining=false.
        smart_runs = [r for r in res["runs"] if r["mode"] == "smart"]
        assert len(smart_runs) == 2
        assert all(r["refining"] is False and r["polls"] >= 2 for r in smart_runs)
    finally:
        server.shutdown()
        server.server_close()


def test_cli_accepts_global_flags_before_and_after_subcommand() -> None:
    parser = fnwave_search.build_parser()
    before = parser.parse_args(["--format", "markdown", "search", "-q", "boom"])
    after = parser.parse_args(["search", "-q", "boom", "--format", "markdown", "--url", "http://127.0.0.1:9999"])
    assert before.format == "markdown"
    assert after.format == "markdown"
    assert after.url == "http://127.0.0.1:9999"
