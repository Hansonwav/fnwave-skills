#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FnWave Skills CLI — concurrent Ordinary + multi-Smart Search with 5+10=15 fusion.

Zero external dependencies (Python 3.9+ standard library only).
Discovers a running local FnWave sidecar via its user-private ``agent-bridge.json``
(or explicit ``--url`` / ``--token`` / ``FNWAVE_API_URL`` / ``FNWAVE_API_TOKEN``),
executes Ordinary Search + multiple Smart Searches concurrently, polls Smart
Search refinement until ``refining == false``, and fuses Top 5 Ordinary + Top 10
Smart candidates into a compact 15-item shortlist for an external AI Agent
(Codex, Claude Code, Gemini CLI, Antigravity) to evaluate.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_ORDINARY_TOP = 5
DEFAULT_SMART_TOP = 10
DEFAULT_WORKERS = 3
MAX_WORKERS = 6
DEFAULT_REFINEMENT_TIMEOUT = 90.0
DEFAULT_REQUEST_TIMEOUT = 25.0
HEALTH_PROBE_TIMEOUT = 1.5
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")


class FnWaveBridgeError(RuntimeError):
    """Structured error raised when FnWave cannot be discovered or queried."""

    def __init__(self, code: str, message: str, *, status: int | None = None, details: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"ok": False, "error": {"code": self.code, "message": self.message}}
        if self.status is not None:
            payload["error"]["status"] = self.status
        if self.details is not None:
            payload["error"]["details"] = self.details
        return payload


def default_discovery_path() -> Path:
    override = str(os.environ.get("FNWAVE_AGENT_BRIDGE_FILE") or "").strip()
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = str(os.environ.get("LOCALAPPDATA") or "").strip()
        root = Path(base) if base else (Path.home() / "AppData" / "Local")
        return root / "FnWave" / "agent-bridge.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "FnWave" / "agent-bridge.json"
    xdg_state = str(os.environ.get("XDG_STATE_HOME") or "").strip()
    root = Path(xdg_state) if xdg_state else (Path.home() / ".local" / "state")
    return root / "fnwave" / "agent-bridge.json"


def _http_json(
    url: str,
    *,
    token: str = "",
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[int, dict[str, str], Any]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    raw_body: bytes | None = None
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=raw_body, headers=headers, method=method)
    # Bypass system HTTP proxies for local loopback requests.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(resp.status)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            text = resp.read().decode("utf-8", errors="replace")
            return status, resp_headers, json.loads(text) if text.strip() else {}
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            parsed = json.loads(raw) if raw.strip() else {"detail": raw}
        except ValueError:
            parsed = {"detail": raw}
        return int(exc.code), resp_headers, parsed
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise FnWaveBridgeError("connection_failed", f"Unable to reach FnWave at {url}: {exc}") from exc


def _probe_health(base_url: str, timeout: float = HEALTH_PROBE_TIMEOUT) -> dict[str, Any] | None:
    try:
        status, _headers, data = _http_json(f"{base_url.rstrip('/')}/health", timeout=timeout)
        if status == 200 and isinstance(data, dict) and data.get("ok"):
            return data
    except FnWaveBridgeError:
        return None
    return None


def resolve_connection(
    *,
    url: str | None = None,
    token: str | None = None,
    discovery_file: Path | None = None,
) -> dict[str, Any]:
    explicit_url = str(url or os.environ.get("FNWAVE_API_URL") or "").strip().rstrip("/")
    explicit_token = str(token or os.environ.get("FNWAVE_API_TOKEN") or "").strip()
    if explicit_url:
        if not explicit_token:
            raise FnWaveBridgeError(
                "missing_token",
                "FNWAVE_API_URL / --url was provided without a token. Pass --token or set FNWAVE_API_TOKEN.",
            )
        health = _probe_health(explicit_url)
        if health is None:
            raise FnWaveBridgeError(
                "fnwave_unreachable",
                f"FnWave sidecar at {explicit_url} did not respond to /health.",
            )
        return {
            "baseUrl": explicit_url,
            "token": explicit_token,
            "mode": "explicit",
            "maxConcurrent": DEFAULT_WORKERS,
            "source": "explicit",
            "health": health,
        }

    path = discovery_file or default_discovery_path()
    if not path.is_file():
        raise FnWaveBridgeError(
            "fnwave_not_running",
            (
                f"No running FnWave Agent Bridge was found at {path}. "
                "Start the FnWave development app first (or pass --url and --token)."
            ),
            details={"discoveryPath": str(path)},
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise FnWaveBridgeError(
            "invalid_discovery_file",
            f"Unable to parse FnWave discovery file {path}: {exc}",
        ) from exc

    candidates: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        active = payload.get("active")
        if isinstance(active, dict):
            candidates.append(active)
        instances = payload.get("instances")
        if isinstance(instances, list):
            for entry in reversed(instances):
                if isinstance(entry, dict) and entry not in candidates:
                    candidates.append(entry)

    for entry in candidates:
        base_url = str(entry.get("baseUrl") or "").strip().rstrip("/")
        if not base_url and entry.get("port"):
            base_url = f"http://127.0.0.1:{int(entry['port'])}"
        entry_token = str(entry.get("token") or "").strip()
        if not base_url or not entry_token:
            continue
        health = _probe_health(base_url)
        if health is not None:
            return {
                "baseUrl": base_url,
                "token": entry_token,
                "mode": str(entry.get("mode") or "unknown"),
                "appVersion": str(entry.get("appVersion") or ""),
                "pid": entry.get("pid"),
                "maxConcurrent": int(entry.get("maxConcurrent") or DEFAULT_WORKERS),
                "source": str(path),
                "health": health,
            }

    raise FnWaveBridgeError(
        "fnwave_not_running",
        (
            f"Found FnWave discovery file {path}, but no listed instance responded to /health. "
            "Launch or restart the FnWave app and retry."
        ),
        details={"discoveryPath": str(path), "checked": len(candidates)},
    )


def _clean_text(value: Any, limit: int = 240) -> str:
    if value is None:
        return ""
    text = _CONTROL_CHARS_RE.sub(" ", str(value))
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return round(num, 2) if math.isfinite(num) else None


def _record_primary_score(record: dict[str, Any]) -> float:
    for key in ("search_score", "smart_search_score", "similarity_score", "lexical_score"):
        val = _to_float(record.get(key))
        if val is not None:
            return val
    return 0.0


def _summarize_record(record: dict[str, Any]) -> dict[str, Any]:
    table_meta = record.get("table_metadata") if isinstance(record.get("table_metadata"), dict) else {}
    meta = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}

    def pick_text(table_key: str, meta_key: str | None = None, limit: int = 220) -> str:
        raw = table_meta.get(table_key)
        if not raw and meta_key:
            raw = meta.get(meta_key)
        return _clean_text(raw, limit=limit)

    ucs = {
        "catid": pick_text("ucsCatid", limit=32),
        "category": pick_text("ucsCategory", limit=64),
        "subcategory": pick_text("ucsSubcategory", limit=64),
        "fxname": pick_text("ucsFxname", limit=96),
    }
    ucs = {k: v for k, v in ucs.items() if v}

    summary = _clean_text(record.get("summary"), limit=240)
    description = pick_text("description", "description", limit=240)
    smart_desc = pick_text("smartDesc", limit=240)
    tags = pick_text("tags", "tags", limit=180)
    category = pick_text("category", "category", limit=64)
    subcategory = pick_text("subcategory", "subcategory", limit=64)
    library = pick_text("library", limit=80)
    note = pick_text("note", limit=160)

    item: dict[str, Any] = {
        "id": int(record.get("id") or 0),
        "database_id": record.get("database_id"),
        "name": _clean_text(record.get("name"), limit=180),
        "path": _clean_text(record.get("path"), limit=320),
        "folder": _clean_text(record.get("folder"), limit=180),
        "extension": _clean_text(record.get("extension"), limit=16),
        "duration": _to_float(record.get("duration")),
        "sample_rate": _to_float(record.get("sample_rate")),
        "channels": _to_float(record.get("channels")),
        "bit_depth": _to_float(record.get("bit_depth")),
    }
    if ucs:
        item["ucs"] = ucs
    if description:
        item["description"] = description
    if smart_desc and smart_desc != description:
        item["smart_desc"] = smart_desc
    if summary and summary not in {description, smart_desc}:
        item["summary"] = summary
    if tags:
        item["tags"] = tags
    if category:
        item["category"] = category
    if subcategory:
        item["subcategory"] = subcategory
    if library:
        item["library"] = library
    if note:
        item["note"] = note
    return item


def _build_search_params(
    *,
    query: str,
    smart: bool,
    page_size: int,
    database_ids: list[int] | None = None,
    folder_prefix: str | None = None,
    filters_json: str | None = None,
    refinement_token: str | None = None,
) -> list[tuple[str, str]]:
    params: list[tuple[str, str]] = [
        ("q", query),
        ("smart", "true" if smart else "false"),
        ("semantic", "true" if smart else "false"),
        # Ordinary search avoids snapshot=true so it never evicts desktop UI paging snapshots.
        ("snapshot", "true" if smart else "false"),
        ("pageSize", str(max(1, min(250, int(page_size))))),
    ]
    if refinement_token:
        params.append(("refinementToken", refinement_token))
    if database_ids:
        for db_id in database_ids:
            params.append(("databaseIds", str(int(db_id))))
    if folder_prefix:
        params.append(("folderPrefix", folder_prefix))
    if filters_json:
        params.append(("filters", filters_json))
    return params


def run_single_search(
    conn: dict[str, Any],
    *,
    query: str,
    smart: bool,
    page_size: int,
    database_ids: list[int] | None = None,
    folder_prefix: str | None = None,
    filters_json: str | None = None,
    refinement_timeout: float = DEFAULT_REFINEMENT_TIMEOUT,
) -> dict[str, Any]:
    """Execute one Ordinary or Smart Search, polling refinementToken until complete."""
    base_url = conn["baseUrl"].rstrip("/")
    token = conn["token"]
    deadline = time.monotonic() + max(5.0, float(refinement_timeout))
    refinement_token: str | None = None
    polls = 0
    started = time.monotonic()

    while True:
        polls += 1
        params = _build_search_params(
            query=query,
            smart=smart,
            page_size=page_size,
            database_ids=database_ids,
            folder_prefix=folder_prefix,
            filters_json=filters_json,
            refinement_token=refinement_token,
        )
        url = f"{base_url}/sound-library/search?{urllib.parse.urlencode(params)}"
        remaining = max(5.0, deadline - time.monotonic())
        status, headers, payload = _http_json(
            url,
            token=token,
            timeout=min(DEFAULT_REQUEST_TIMEOUT, remaining + 5.0),
        )
        if status == 429:
            retry_after = float(headers.get("retry-after") or 1.5)
            if time.monotonic() + retry_after >= deadline:
                raise FnWaveBridgeError(
                    "rate_limited",
                    f"FnWave agent concurrency limit exceeded for query '{query}'.",
                    status=429,
                    details=payload,
                )
            time.sleep(min(retry_after, 3.0))
            continue
        if status == 409 and refinement_token is not None:
            # Snapshot expired mid-poll; restart cleanly once.
            refinement_token = None
            continue
        if status >= 400:
            detail = payload.get("detail") if isinstance(payload, dict) else payload
            raise FnWaveBridgeError(
                "search_http_error",
                f"FnWave search failed (HTTP {status}) for query '{query}': {detail}",
                status=status,
                details=detail,
            )

        refining = bool(payload.get("refining")) if isinstance(payload, dict) else False
        if not smart or not refining:
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
            records = list(payload.get("records") or []) if isinstance(payload, dict) else []
            return {
                "query": query,
                "mode": "smart" if smart else "ordinary",
                "ok": True,
                "records": records,
                "total": int(payload.get("total") or len(records)) if isinstance(payload, dict) else len(records),
                "smart": bool(payload.get("smart")) if isinstance(payload, dict) else smart,
                "refining": refining,
                "warning": str(payload.get("warning") or "") if isinstance(payload, dict) else "",
                "expansion": payload.get("expansion") if isinstance(payload, dict) else None,
                "workflow_pending": list(payload.get("workflow_pending") or []) if isinstance(payload, dict) else [],
                "polls": polls,
                "elapsed_ms": elapsed_ms,
            }

        if time.monotonic() >= deadline:
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
            records = list(payload.get("records") or []) if isinstance(payload, dict) else []
            return {
                "query": query,
                "mode": "smart",
                "ok": True,
                "records": records,
                "total": int(payload.get("total") or len(records)),
                "smart": bool(payload.get("smart")),
                "refining": True,
                "warning": (
                    str(payload.get("warning") or "")
                    + " Timed out waiting for Smart Search refinement; provisional results returned."
                ).strip(),
                "expansion": payload.get("expansion"),
                "workflow_pending": list(payload.get("workflow_pending") or []),
                "polls": polls,
                "elapsed_ms": elapsed_ms,
            }

        next_token = payload.get("refinement_token")
        refinement_token = str(next_token) if next_token else refinement_token
        if not refinement_token:
            time.sleep(0.25)


def fuse_ordinary_and_smart_candidates(
    ordinary_runs: list[dict[str, Any]],
    smart_runs: list[dict[str, Any]],
    *,
    ordinary_top: int = DEFAULT_ORDINARY_TOP,
    ordinary_percent: float | None = None,
    smart_top: int = DEFAULT_SMART_TOP,
    backfill: bool = True,
) -> dict[str, Any]:
    """Fuse top Ordinary Search and top multi-Smart Search records into a compact shortlist.

    Default policy:
    - Take Top 5 highest-scoring Ordinary Search records (or top P% when
      ``ordinary_percent`` is explicitly requested).
    - Pool all parallel Smart Search records by asset ID (keeping the highest
      score and recording every matching query), sorted descending by score.
    - Merge Ordinary + Smart: overlapping assets are tagged with both channels
      ``["ordinary", "smart"]`` (a high-confidence dual hit). When
      ``backfill=True`` (default), Smart Search continues down its ranked list
      until ``ordinary_count + smart_top`` unique candidates (default 15) are
      collected or Smart candidates are exhausted.
    """
    ordinary_pool: dict[int, dict[str, Any]] = {}
    ordinary_total_seen = 0
    for run in ordinary_runs:
        if not run.get("ok"):
            continue
        records = list(run.get("records") or [])
        ordinary_total_seen = max(ordinary_total_seen, int(run.get("total") or len(records)))
        for idx, rec in enumerate(records, start=1):
            aid = int(rec.get("id") or 0)
            if aid <= 0:
                continue
            score = _record_primary_score(rec)
            hit = {"mode": "ordinary", "query": run["query"], "rank": idx, "score": score}
            existing = ordinary_pool.get(aid)
            if existing is None:
                ordinary_pool[aid] = {
                    "record": rec,
                    "ordinary_score": score,
                    "lexical_score": _to_float(rec.get("lexical_score")),
                    "hits": [hit],
                }
            else:
                existing["hits"].append(hit)
                if score > existing["ordinary_score"]:
                    existing["record"] = rec
                    existing["ordinary_score"] = score
                    existing["lexical_score"] = _to_float(rec.get("lexical_score"))

    ordinary_ranked = sorted(
        ordinary_pool.values(),
        key=lambda item: (-float(item["ordinary_score"]), int(item["record"].get("id") or 0)),
    )
    if ordinary_percent is not None and ordinary_percent > 0:
        base_n = ordinary_total_seen or len(ordinary_ranked)
        ord_limit = max(1, min(len(ordinary_ranked), math.ceil(base_n * (float(ordinary_percent) / 100.0))))
        if ordinary_top > 0:
            ord_limit = min(ord_limit, int(ordinary_top))
    else:
        ord_limit = max(0, int(ordinary_top))
    selected_ordinary = ordinary_ranked[:ord_limit]

    smart_pool: dict[int, dict[str, Any]] = {}
    for run in smart_runs:
        if not run.get("ok"):
            continue
        records = list(run.get("records") or [])
        for idx, rec in enumerate(records, start=1):
            aid = int(rec.get("id") or 0)
            if aid <= 0:
                continue
            score = _record_primary_score(rec)
            hit = {"mode": "smart", "query": run["query"], "rank": idx, "score": score}
            existing = smart_pool.get(aid)
            if existing is None:
                smart_pool[aid] = {
                    "record": rec,
                    "smart_score": score,
                    "smart_lexical": _to_float(rec.get("smart_search_score")),
                    "semantic_score": _to_float(rec.get("semantic_score") or rec.get("clap_score")),
                    "dsp_score": _to_float(rec.get("dsp_score")),
                    "hits": [hit],
                }
            else:
                existing["hits"].append(hit)
                if score > existing["smart_score"]:
                    existing["record"] = rec
                    existing["smart_score"] = score
                    existing["smart_lexical"] = _to_float(rec.get("smart_search_score"))
                    existing["semantic_score"] = _to_float(rec.get("semantic_score") or rec.get("clap_score"))
                    existing["dsp_score"] = _to_float(rec.get("dsp_score"))

    smart_ranked = sorted(
        smart_pool.values(),
        key=lambda item: (
            -float(item["smart_score"]),
            -len(item["hits"]),
            int(item["record"].get("id") or 0),
        ),
    )

    target_total = len(selected_ordinary) + max(0, int(smart_top))
    by_id: dict[int, dict[str, Any]] = {}
    ordered_ids: list[int] = []

    for entry in selected_ordinary:
        rec = entry["record"]
        aid = int(rec["id"])
        item = _summarize_record(rec)
        item["channels_hit"] = ["ordinary"]
        item["scores"] = {
            "final": entry["ordinary_score"],
            "ordinary": entry["ordinary_score"],
            "smart": None,
            "smart_lexical": None,
            "semantic": None,
            "lexical": entry["lexical_score"],
            "dsp": _to_float(rec.get("dsp_score")),
        }
        item["matched_queries"] = list(entry["hits"])
        by_id[aid] = item
        ordered_ids.append(aid)

    raw_smart_limit = max(0, int(smart_top))
    smart_added = 0
    overlap_count = 0

    for idx, entry in enumerate(smart_ranked):
        rec = entry["record"]
        aid = int(rec["id"])
        if not backfill and idx >= raw_smart_limit:
            break
        if backfill and len(ordered_ids) >= target_total and aid not in by_id:
            break
        if aid in by_id:
            overlap_count += 1
            existing = by_id[aid]
            if "smart" not in existing["channels_hit"]:
                existing["channels_hit"].append("smart")
            existing["scores"]["smart"] = entry["smart_score"]
            existing["scores"]["smart_lexical"] = entry["smart_lexical"]
            existing["scores"]["semantic"] = entry["semantic_score"]
            if entry["dsp_score"] is not None:
                existing["scores"]["dsp"] = entry["dsp_score"]
            existing["scores"]["final"] = max(
                float(existing["scores"]["ordinary"] or 0.0),
                float(entry["smart_score"]),
            )
            existing["matched_queries"].extend(entry["hits"])
            continue

        item = _summarize_record(rec)
        item["channels_hit"] = ["smart"]
        item["scores"] = {
            "final": entry["smart_score"],
            "ordinary": None,
            "smart": entry["smart_score"],
            "smart_lexical": entry["smart_lexical"],
            "semantic": entry["semantic_score"],
            "lexical": _to_float(rec.get("lexical_score")),
            "dsp": entry["dsp_score"],
        }
        item["matched_queries"] = list(entry["hits"])
        by_id[aid] = item
        ordered_ids.append(aid)
        smart_added += 1

    # Present highest final score first, breaking ties by dual-channel hit and query count.
    candidates = [by_id[aid] for aid in ordered_ids]
    candidates.sort(
        key=lambda c: (
            -float(c["scores"]["final"] or 0.0),
            0 if len(c["channels_hit"]) > 1 else 1,
            -len(c["matched_queries"]),
            int(c["id"]),
        )
    )
    for rank, candidate in enumerate(candidates, start=1):
        candidate["rank"] = rank

    return {
        "candidates": candidates,
        "summary": {
            "total_candidates": len(candidates),
            "target_total": target_total,
            "ordinary_selected": len(selected_ordinary),
            "smart_unique_added": smart_added,
            "dual_channel_overlaps": overlap_count,
            "backfill": bool(backfill),
            "ordinary_pool_size": len(ordinary_pool),
            "smart_pool_size": len(smart_pool),
        },
    }


def _dedupe_queries(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in values:
        text = " ".join(str(raw or "").split())
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def execute_slot_search(
    conn: dict[str, Any],
    *,
    ordinary_queries: list[str],
    smart_queries: list[str],
    ordinary_top: int = DEFAULT_ORDINARY_TOP,
    ordinary_percent: float | None = None,
    smart_top: int = DEFAULT_SMART_TOP,
    backfill: bool = True,
    database_ids: list[int] | None = None,
    folder_prefix: str | None = None,
    filters_json: str | None = None,
    workers: int = DEFAULT_WORKERS,
    refinement_timeout: float = DEFAULT_REFINEMENT_TIMEOUT,
) -> dict[str, Any]:
    ord_q = _dedupe_queries(ordinary_queries)
    smt_q = _dedupe_queries(smart_queries)
    if not ord_q and not smt_q:
        raise FnWaveBridgeError("empty_query", "Provide at least one --query or --smart-query.")

    ord_page_size = max(20, int(ordinary_top) * 3)
    smt_page_size = max(25, int(smart_top) * 3)

    tasks: list[tuple[str, bool, int]] = []
    for q in ord_q:
        tasks.append((q, False, ord_page_size))
    for q in smt_q:
        tasks.append((q, True, smt_page_size))

    max_workers = max(1, min(MAX_WORKERS, int(workers), int(conn.get("maxConcurrent") or MAX_WORKERS), len(tasks)))
    ordinary_runs: list[dict[str, Any]] = []
    smart_runs: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    def _run_task(task: tuple[str, bool, int]) -> dict[str, Any]:
        q, is_smart, page_size = task
        try:
            return run_single_search(
                conn,
                query=q,
                smart=is_smart,
                page_size=page_size,
                database_ids=database_ids,
                folder_prefix=folder_prefix,
                filters_json=filters_json,
                refinement_timeout=refinement_timeout,
            )
        except FnWaveBridgeError as exc:
            return {
                "query": q,
                "mode": "smart" if is_smart else "ordinary",
                "ok": False,
                "records": [],
                "total": 0,
                "error": exc.to_dict()["error"],
            }

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {pool.submit(_run_task, task): idx for idx, task in enumerate(tasks)}
        ordered_results: list[dict[str, Any] | None] = [None] * len(tasks)
        for fut in as_completed(future_map):
            ordered_results[future_map[fut]] = fut.result()

    for res in ordered_results:
        if res is None:
            continue
        if not res.get("ok"):
            errors.append({"query": res["query"], "mode": res["mode"], "error": res.get("error")})
        if res["mode"] == "ordinary":
            ordinary_runs.append(res)
        else:
            smart_runs.append(res)

    fused = fuse_ordinary_and_smart_candidates(
        ordinary_runs,
        smart_runs,
        ordinary_top=ordinary_top,
        ordinary_percent=ordinary_percent,
        smart_top=smart_top,
        backfill=backfill,
    )
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)

    return {
        "ok": True,
        "elapsed_ms": elapsed_ms,
        "workers": max_workers,
        "queries": {
            "ordinary": ord_q,
            "smart": smt_q,
        },
        "runs": [
            {
                "mode": run["mode"],
                "query": run["query"],
                "ok": run["ok"],
                "total": run.get("total", 0),
                "returned": len(run.get("records") or []),
                "refining": run.get("refining", False),
                "polls": run.get("polls", 1),
                "elapsed_ms": run.get("elapsed_ms"),
                **({"warning": run["warning"]} if run.get("warning") else {}),
                **({"error": run["error"]} if run.get("error") else {}),
            }
            for run in [*ordinary_runs, *smart_runs]
        ],
        "summary": fused["summary"],
        "candidates": fused["candidates"],
        **({"errors": errors} if errors else {}),
    }


def _format_markdown(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    if "slots" in payload:
        for slot in payload["slots"]:
            lines.append(f"## Slot: {slot['slot']}")
            lines.append(_format_markdown(slot["result"]))
            lines.append("")
        return "\n".join(lines).rstrip()

    summary = payload.get("summary") or {}
    lines.append(
        f"FnWave Shortlist: {summary.get('total_candidates', 0)} candidates "
        f"(ordinary={summary.get('ordinary_selected', 0)}, "
        f"smart_added={summary.get('smart_unique_added', 0)}, "
        f"dual_hit={summary.get('dual_channel_overlaps', 0)}, "
        f"elapsed={payload.get('elapsed_ms')}ms)"
    )
    lines.append("")
    lines.append("| # | ID | Name | Channels | Final | Ord | Smart | Sem | Dur(s) | UCS | Notes / Desc | Path |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for item in payload.get("candidates") or []:
        scores = item.get("scores") or {}
        ucs = item.get("ucs") or {}
        ucs_text = ucs.get("catid") or "/".join(p for p in (ucs.get("category"), ucs.get("subcategory")) if p)
        desc = item.get("smart_desc") or item.get("description") or item.get("summary") or item.get("tags") or ""
        desc = desc.replace("|", "/")[:90]
        name = str(item.get("name") or "").replace("|", "/")
        path = str(item.get("path") or "").replace("|", "/")
        lines.append(
            f"| {item.get('rank')} | {item.get('id')} | {name} | {'+'.join(item.get('channels_hit') or [])} | "
            f"{scores.get('final') if scores.get('final') is not None else '-'} | "
            f"{scores.get('ordinary') if scores.get('ordinary') is not None else '-'} | "
            f"{scores.get('smart') if scores.get('smart') is not None else '-'} | "
            f"{scores.get('semantic') if scores.get('semantic') is not None else '-'} | "
            f"{item.get('duration') if item.get('duration') is not None else '-'} | "
            f"{ucs_text or '-'} | {desc or '-'} | `{path}` |"
        )
    return "\n".join(lines)


def _cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    conn = resolve_connection(url=args.url, token=args.token, discovery_file=Path(args.bridge_file) if args.bridge_file else None)
    status, _headers, dbs = _http_json(f"{conn['baseUrl']}/sound-library/databases", token=conn["token"])
    if status >= 400:
        raise FnWaveBridgeError("databases_failed", f"Authenticated check failed (HTTP {status})", status=status, details=dbs)
    db_list = list(dbs.get("databases") or []) if isinstance(dbs, dict) else []
    return {
        "ok": True,
        "connection": {
            "baseUrl": conn["baseUrl"],
            "mode": conn.get("mode"),
            "appVersion": conn.get("appVersion"),
            "pid": conn.get("pid"),
            "maxConcurrent": conn.get("maxConcurrent"),
            "source": conn.get("source"),
        },
        "databaseCount": len(db_list),
        "databases": [
            {
                "id": d.get("id"),
                "name": d.get("name"),
                "asset_count": d.get("asset_count"),
                "online_count": d.get("online_count"),
            }
            for d in db_list
        ],
    }


def _cmd_databases(args: argparse.Namespace) -> dict[str, Any]:
    conn = resolve_connection(url=args.url, token=args.token, discovery_file=Path(args.bridge_file) if args.bridge_file else None)
    status, _headers, data = _http_json(f"{conn['baseUrl']}/sound-library/databases", token=conn["token"])
    if status >= 400:
        raise FnWaveBridgeError("databases_failed", f"HTTP {status}", status=status, details=data)
    return {"ok": True, **(data if isinstance(data, dict) else {"databases": []})}


def _cmd_similar(args: argparse.Namespace) -> dict[str, Any]:
    conn = resolve_connection(url=args.url, token=args.token, discovery_file=Path(args.bridge_file) if args.bridge_file else None)
    params: list[tuple[str, str]] = [("top", str(max(1, min(100, int(args.top)))))]
    for db_id in args.database_ids or []:
        params.append(("databaseIds", str(int(db_id))))
    url = f"{conn['baseUrl']}/sound-library/assets/{int(args.asset_id)}/similar?{urllib.parse.urlencode(params)}"
    status, _headers, data = _http_json(url, token=conn["token"], timeout=60.0)
    if status >= 400:
        raise FnWaveBridgeError("similar_failed", f"HTTP {status}", status=status, details=data)
    records = list(data.get("records") or []) if isinstance(data, dict) else []
    candidates = []
    for idx, rec in enumerate(records, start=1):
        item = _summarize_record(rec)
        item["rank"] = idx
        item["scores"] = {
            "final": _record_primary_score(rec),
            "semantic": _to_float(rec.get("semantic_score") or rec.get("clap_score")),
            "dsp": _to_float(rec.get("dsp_score")),
        }
        candidates.append(item)
    return {
        "ok": True,
        "seed": _summarize_record(data["asset"]) if isinstance(data, dict) and isinstance(data.get("asset"), dict) else {"id": int(args.asset_id)},
        "total": len(candidates),
        "candidates": candidates,
    }


def _cmd_search(args: argparse.Namespace) -> dict[str, Any]:
    conn = resolve_connection(url=args.url, token=args.token, discovery_file=Path(args.bridge_file) if args.bridge_file else None)
    ordinary_queries = list(args.query or [])
    smart_queries = list(args.smart_query or [])
    if not args.no_primary_smart:
        smart_queries = [*ordinary_queries, *smart_queries]
    return execute_slot_search(
        conn,
        ordinary_queries=ordinary_queries,
        smart_queries=smart_queries,
        ordinary_top=args.ordinary_top,
        ordinary_percent=args.ordinary_percent,
        smart_top=args.smart_top,
        backfill=not args.no_backfill,
        database_ids=args.database_ids,
        folder_prefix=args.folder_prefix,
        filters_json=args.filters,
        workers=args.workers,
        refinement_timeout=args.timeout,
    )


def _cmd_batch(args: argparse.Namespace) -> dict[str, Any]:
    conn = resolve_connection(url=args.url, token=args.token, discovery_file=Path(args.bridge_file) if args.bridge_file else None)
    if args.spec_file:
        raw_spec = Path(args.spec_file).read_text(encoding="utf-8-sig")
    elif args.spec_json:
        raw_spec = args.spec_json.lstrip("\ufeff")
    else:
        raw_spec = sys.stdin.read().lstrip("\ufeff")
    try:
        slots = json.loads(raw_spec)
    except ValueError as exc:
        raise FnWaveBridgeError("invalid_batch_spec", f"Invalid batch JSON: {exc}") from exc
    if not isinstance(slots, list) or not slots:
        raise FnWaveBridgeError("invalid_batch_spec", "Batch spec must be a non-empty JSON array of slot objects.")

    started = time.monotonic()
    slot_results: list[dict[str, Any]] = []
    for idx, spec in enumerate(slots, start=1):
        if not isinstance(spec, dict):
            raise FnWaveBridgeError("invalid_batch_spec", f"Slot #{idx} must be an object.")
        slot_name = str(spec.get("slot") or spec.get("name") or f"slot_{idx}")
        primary = spec.get("query")
        ordinary_queries = list(spec.get("ordinary_queries") or ([] if not primary else [str(primary)]))
        extra_smart = [str(q) for q in (spec.get("smart_queries") or []) if str(q).strip()]
        include_primary_smart = bool(spec.get("include_primary_smart", True))
        smart_queries = ([*ordinary_queries, *extra_smart] if include_primary_smart else extra_smart)
        res = execute_slot_search(
            conn,
            ordinary_queries=ordinary_queries,
            smart_queries=smart_queries,
            ordinary_top=int(spec.get("ordinary_top", args.ordinary_top)),
            ordinary_percent=spec.get("ordinary_percent", args.ordinary_percent),
            smart_top=int(spec.get("smart_top", args.smart_top)),
            backfill=bool(spec.get("backfill", not args.no_backfill)),
            database_ids=spec.get("database_ids", args.database_ids),
            folder_prefix=spec.get("folder_prefix", args.folder_prefix),
            filters_json=json.dumps(spec["filters"]) if isinstance(spec.get("filters"), dict) else args.filters,
            workers=args.workers,
            refinement_timeout=args.timeout,
        )
        slot_results.append({"slot": slot_name, "result": res})

    return {
        "ok": True,
        "elapsed_ms": round((time.monotonic() - started) * 1000.0, 1),
        "slots": slot_results,
    }


def build_parser() -> argparse.ArgumentParser:
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("--url", default=argparse.SUPPRESS, help="Explicit FnWave sidecar base URL (overrides discovery).")
    sub_common.add_argument("--token", default=argparse.SUPPRESS, help="Explicit Bearer token (overrides discovery).")
    sub_common.add_argument("--bridge-file", default=argparse.SUPPRESS, help="Explicit path to agent-bridge.json.")
    sub_common.add_argument("--format", choices=("json", "markdown"), default=argparse.SUPPRESS, help="Output format (default: json).")

    parser = argparse.ArgumentParser(
        prog="fnwave_search.py",
        description="FnWave Skills local search client (concurrent Ordinary + multi-Smart Search with 5+10=15 fusion).",
    )
    parser.add_argument("--url", default=None, help="Explicit FnWave sidecar base URL (overrides discovery).")
    parser.add_argument("--token", default=None, help="Explicit Bearer token (overrides discovery).")
    parser.add_argument("--bridge-file", default=None, help="Explicit path to agent-bridge.json.")
    parser.add_argument("--format", choices=("json", "markdown"), default="json", help="Output format (default: json).")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", parents=[sub_common], help="Check connection to the running local FnWave sidecar.")
    sub.add_parser("databases", parents=[sub_common], help="List available FnWave sound databases.")

    sim = sub.add_parser("similar", parents=[sub_common], help="Find acoustically similar sounds for an asset ID.")
    sim.add_argument("asset_id", type=int, help="Seed sound asset ID.")
    sim.add_argument("--top", type=int, default=10, help="Number of similar sounds to return (default: 10).")
    sim.add_argument("--database-ids", type=int, nargs="*", default=None, help="Restrict search to database IDs.")

    def _add_search_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--ordinary-top", type=int, default=DEFAULT_ORDINARY_TOP, help="Top N ordinary search results (default: 5).")
        p.add_argument("--ordinary-percent", type=float, default=None, help="Optional top percentage for ordinary search (e.g. 5 for top 5%%).")
        p.add_argument("--smart-top", type=int, default=DEFAULT_SMART_TOP, help="Top N smart search results (default: 10).")
        p.add_argument("--no-backfill", action="store_true", help="Do not backfill duplicates when ordinary and smart overlap.")
        p.add_argument("--database-ids", type=int, nargs="*", default=None, help="Restrict search to specific database IDs.")
        p.add_argument("--folder-prefix", default=None, help="Restrict search to a folder path prefix.")
        p.add_argument("--filters", default=None, help="FnWave filters JSON object string.")
        p.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="Max concurrent requests (default: 3, max: 6).")
        p.add_argument("--timeout", type=float, default=DEFAULT_REFINEMENT_TIMEOUT, help="Smart Search refinement timeout in seconds (default: 90).")

    search_p = sub.add_parser("search", parents=[sub_common], help="Run concurrent Ordinary Search + multi-query Smart Search and fuse Top 5 + Top 10 = 15 candidates.")
    search_p.add_argument("-q", "--query", action="append", default=[], help="Primary query (runs Ordinary Search and Smart Search; repeatable).")
    search_p.add_argument("-s", "--smart-query", action="append", default=[], help="Additional Smart Search query angle (repeatable).")
    search_p.add_argument("--no-primary-smart", action="store_true", help="Run --query only as Ordinary Search (use only --smart-query for Smart Search).")
    _add_search_common(search_p)

    batch_p = sub.add_parser("batch", parents=[sub_common], help="Run multiple sound slots from JSON, returning an independent 5+10=15 shortlist per slot.")
    batch_p.add_argument("--spec-json", default=None, help="Inline JSON array of slot objects.")
    batch_p.add_argument("--spec-file", default=None, help="Path to JSON file containing slot objects.")
    _add_search_common(batch_p)

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            result = _cmd_status(args)
        elif args.command == "databases":
            result = _cmd_databases(args)
        elif args.command == "similar":
            result = _cmd_similar(args)
        elif args.command == "search":
            result = _cmd_search(args)
        elif args.command == "batch":
            result = _cmd_batch(args)
        else:
            raise FnWaveBridgeError("unknown_command", f"Unsupported command: {args.command}")
    except FnWaveBridgeError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2))
        return 1

    if args.format == "markdown" and args.command in {"search", "batch"}:
        print(_format_markdown(result))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
