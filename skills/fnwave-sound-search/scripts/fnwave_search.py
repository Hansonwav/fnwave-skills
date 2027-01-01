#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local FnWave sound search. Use one concise -q first, add -s only as needed."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor, as_completed
import http.client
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
from typing import Any, BinaryIO

DEFAULT_ORDINARY_TOP = 5
DEFAULT_SMART_TOP = 10
DEFAULT_WORKERS = 3
MAX_WORKERS = 6
DEFAULT_REFINEMENT_TIMEOUT = 90.0
DEFAULT_REQUEST_TIMEOUT = 25.0
HEALTH_PROBE_TIMEOUT = 1.5
MAX_AUDIO_BYTES = 128 * 1024 * 1024
QUERY_EXTENSIONS = frozenset((
    ".wav", ".wave", ".bwf", ".rf64", ".w64", ".aif", ".aiff", ".aifc", ".flac",
    ".caf", ".au", ".snd", ".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus",
))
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


def loopback_url(value: str) -> str:
    """Accept only a local origin. Never pass a bearer to a proxy or redirect."""
    try:
        parts = urllib.parse.urlsplit(value)
        host = {"127.0.0.1": "127.0.0.1", "localhost": "127.0.0.1", "::1": "[::1]"}[parts.hostname]
        if (parts.scheme in ("http", "https") and parts.port and not parts.username
                and "@" not in parts.netloc and not parts.query and not parts.fragment
                and parts.path in ("", "/")):
            return f"{parts.scheme}://{host}:{parts.port}"
    except (KeyError, ValueError):
        pass
    raise FnWaveBridgeError("invalid_origin", "Expected a loopback origin with an explicit port.")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _http_json(
    url: str,
    *,
    token: str = "",
    method: str = "GET",
    body: dict[str, Any] | None = None,
    audio: BinaryIO | None = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
    revision: str = "",
) -> tuple[int, dict[str, str], Any]:
    headers = {"Accept": "application/json"}
    if revision:
        headers["X-Host-Selection"] = revision
    if token:
        headers["Authorization"] = f"Bearer {token}"
    raw_body: bytes | BinaryIO | None = None
    if audio is not None:
        headers["Content-Type"] = "application/octet-stream"
        headers["Content-Length"] = str(os.fstat(audio.fileno()).st_size)
        raw_body = audio
    elif body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=raw_body, headers=headers, method=method)
    # Bypass system HTTP proxies for local loopback requests.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(resp.status)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            text = resp.read().decode("utf-8", errors="replace")
            return status, resp_headers, json.loads(text) if text.strip() else {}
    except ValueError as exc:
        raise FnWaveBridgeError("invalid_response", "FnWave did not return JSON.") from exc
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            exc.close()
            raise FnWaveBridgeError("redirect_blocked", "FnWave redirects are disabled.") from exc
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            parsed = json.loads(raw) if raw.strip() else {"detail": raw}
        except ValueError:
            parsed = {"detail": raw}
        return int(exc.code), resp_headers, parsed
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise FnWaveBridgeError("connection_failed", "No response from the local FnWave instance.") from exc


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
        explicit_url = loopback_url(explicit_url)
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
                "Check that FnWave is running with Agent Bridge enabled. Release builds require opt-in and Pro."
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
    if isinstance(payload, dict) and payload.get("schemaVersion", 1) == 1:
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
        if "scopes" in entry and "sound-search:read" not in (entry.get("scopes") or []):
            continue
        if not base_url and entry.get("port"):
            base_url = f"http://127.0.0.1:{entry['port']}"
        entry_token = str(entry.get("token") or "").strip()
        if not base_url or not entry_token:
            continue
        try:
            base_url = loopback_url(base_url)
            concurrency = int(entry.get("maxConcurrent") or DEFAULT_WORKERS)
        except (ValueError, TypeError, FnWaveBridgeError):
            continue
        health = _probe_health(base_url)
        if health is not None:
            return {
                "baseUrl": base_url,
                "token": entry_token,
                "mode": str(entry.get("mode") or "unknown"),
                "appVersion": str(entry.get("appVersion") or ""),
                "pid": entry.get("pid"),
                "maxConcurrent": concurrency,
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
        "name": str(record.get("name") or ""),
        "path": str(record.get("path") or ""),
        "folder": str(record.get("folder") or ""),
        "extension": _clean_text(record.get("extension"), limit=16),
        "duration": record.get("duration"),
        "sample_rate": _to_float(record.get("sample_rate")),
        "channels": _to_float(record.get("channels")),
        "bit_depth": _to_float(record.get("bit_depth")),
    }
    for field in ("personalized_rank", "personalized_score", "match_mode", "ucs_score"):
        if record.get(field) is not None:
            item[field] = record[field]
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


def _numeric_match(record, filters):
    """Recheck requested numeric constraints at full precision."""
    for key, field in (("duration", "duration"), ("sampleRate", "sample_rate"),
                       ("channels", "channels"), ("bitDepth", "bit_depth")):
        rule = filters.get(key)
        if not rule:
            continue
        raw = record.get(field)
        values = rule.get("values") or []
        if raw is None:
            if "__empty__" in values:
                continue
            return False
        n = float(raw)
        if not math.isfinite(n):
            return False
        if values and not any(n == float(v) for v in values if v != "__empty__"):
            return False
        if rule.get("min") not in ("", None) and n < float(rule["min"]):
            return False
        if rule.get("max") not in ("", None) and n > float(rule["max"]):
            return False
    return True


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
    ordinary_percent: float | None = None,
) -> dict[str, Any]:
    """Wait for a final ranking, using the same scope on every continuation."""
    started = time.monotonic()
    deadline = started + refinement_timeout
    mode = "smart" if smart else "ordinary"
    refinement_token = cursor = None
    records: list[dict] = []
    polls = restarts = 0
    seen_cursors: set[str] = set()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FnWaveBridgeError("refinement_timeout", "No final ranking before the deadline.")
        params = _build_search_params(
            query=query, smart=smart, page_size=page_size, database_ids=database_ids,
            folder_prefix=folder_prefix, filters_json=filters_json, refinement_token=refinement_token,
        )
        if ordinary_percent is not None:
            # Freeze membership for percentages. Normal keyword searches need no snapshot.
            params = [(k, "true" if k == "snapshot" else v) for k, v in params]
        if cursor:
            params.append(("cursor", cursor))
        polls += 1
        status, headers, payload = _http_json(
            f"{conn['baseUrl']}/sound-library/search?{urllib.parse.urlencode(params)}",
            token=conn["token"], timeout=min(DEFAULT_REQUEST_TIMEOUT, remaining),
        )
        if status == 429:
            try:
                delay = float(headers.get("retry-after", 1.5))
            except ValueError:
                delay = 1.5
            if not math.isfinite(delay) or time.monotonic() + delay >= deadline:
                raise FnWaveBridgeError("rate_limited", "FnWave is busy.", status=status)
            time.sleep(max(delay, 0.1))
            continue
        if status == 409 and refinement_token and not restarts:
            restarts += 1
            refinement_token = None
            continue
        if status >= 400:
            raise FnWaveBridgeError("search_http_error", f"Search failed (HTTP {status}).", status=status)
        if not isinstance(payload, dict) or not isinstance(payload.get("records"), list):
            raise FnWaveBridgeError("invalid_response", "Missing search records.")
        if payload.get("refining") is True:
            refinement_token = payload.get("refinement_token")
            if not refinement_token or polls > 2:
                time.sleep(min(0.2, max(0, deadline - time.monotonic())))
            continue
        if payload.get("refining") is not False or payload.get("workflow_pending"):
            raise FnWaveBridgeError("unconfirmed_search", "FnWave has not confirmed completion.")
        if smart and payload.get("smart") is not True:
            raise FnWaveBridgeError("smart_unavailable", payload.get("warning") or
                                    "No completed Smart Search. Check model readiness and query length.")
        page = payload["records"]
        if any(not isinstance(row, dict) or type(row.get("id")) is not int for row in page):
            raise FnWaveBridgeError("invalid_response", "Missing asset ID.")
        records.extend(page)
        total = int(payload.get("total", len(records)))
        if ordinary_percent is not None and len(records) < math.ceil(total * ordinary_percent / 100):
            cursor = payload.get("next_cursor")
            if not cursor or cursor in seen_cursors or not page:
                raise FnWaveBridgeError("incomplete_page", "Unable to fetch the requested percentage.")
            seen_cursors.add(cursor)
            refinement_token = None
            continue
        warning = payload.get("warning") or ""
        if filters_json:
            rules = json.loads(filters_json)
            checked = [dict(row, _app_rank=rank) for rank, row in enumerate(records, 1)
                       if _numeric_match(row, rules)]
            if len(checked) < len(records):
                warning = (warning + " Excluded results with missing or out-of-range numeric fields.").strip()
            records = checked
        coverage = payload.get("index_coverage") or {}
        return {
            "query": query, "mode": mode, "ok": True, "records": records, "total": total,
            "smart": bool(payload.get("smart")), "refining": False,
            "warning": warning,
            "index_coverage": coverage, "search_revision": payload.get("search_revision"),
            "semantic_hits": sum(row.get("semantic_score") is not None or row.get("clap_score") is not None
                                 for row in records),
            "polls": polls, "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
        }


def fuse_ordinary_and_smart_candidates(
    ordinary_runs: list[dict[str, Any]],
    smart_runs: list[dict[str, Any]],
    *,
    ordinary_top: int = DEFAULT_ORDINARY_TOP,
    ordinary_percent: float | None = None,
    smart_top: int = DEFAULT_SMART_TOP,
    backfill: bool = True,
) -> dict[str, Any]:
    """Preserve App order within each query. Allocate seats before annotating overlaps."""
    pools: dict[str, dict[int, dict]] = {"ordinary": {}, "smart": {}}
    for channel, runs, limit in (("ordinary", ordinary_runs, ordinary_top), ("smart", smart_runs, smart_top)):
        percent = ordinary_percent if channel == "ordinary" else None
        if limit == 0 and not percent:
            continue
        for run in runs:
            if not run.get("ok") or run.get("refining") or (channel == "smart" and run.get("smart") is False):
                continue
            rows = run["records"]
            if percent:
                rows = rows[:math.ceil(run["total"] * percent / 100)]
            for rank, rec in enumerate(rows, 1):
                aid = int(rec.get("id") or 0)
                if aid <= 0:
                    continue
                score = _record_primary_score(rec)
                rank = rec.get("_app_rank", rank)
                hit = {"mode": channel, "query": run["query"], "rank": rank, "score": score}
                entry = pools[channel].setdefault(aid, {"hits": [], "best": hit, "record": rec})
                entry["hits"].append(hit)
                if (rank, -score) < (entry["best"]["rank"], -entry["best"]["score"]):
                    entry.update(best=hit, record=rec)

    def ranked(channel):
        # Multiple queries get a turn at each rank. Never sort a single App page by raw score.
        pool = pools[channel]
        return sorted(pool, key=lambda aid: (pool[aid]["best"]["rank"], -pool[aid]["best"]["score"]))

    ordinary, smart = ranked("ordinary"), ranked("smart")
    n = len(ordinary) if ordinary_percent else (ordinary_top if ordinary_runs else 0)
    m = smart_top if smart_runs else 0
    chosen_ord = ordinary[:n]
    selected = dict.fromkeys(chosen_ord + smart[:m])
    if backfill:
        for pool in (smart[m:], ordinary[n:]):
            for aid in pool:
                if len(selected) >= n + m:
                    break
                selected[aid] = None

    candidates = []
    for aid in selected:
        o = pools["ordinary"].get(aid)
        s = pools["smart"].get(aid)
        # Separate App ranks and component scores from the presentation order.
        primary = s or o
        rec = primary["record"]
        item = _summarize_record(rec)
        item["channels_hit"] = [key for key in pools if aid in pools[key]]
        item["matched_queries"] = [hit for entry in (o, s) if entry for hit in entry["hits"]]
        item["app_ranks"] = {k: p[aid]["best"]["rank"] for k, p in pools.items() if aid in p}
        item["scores"] = {
            "final": primary["best"]["score"],
            "ordinary": o["best"]["score"] if o else None,
            "smart": s["best"]["score"] if s else None,
            "smart_lexical": _to_float(rec.get("smart_search_score")) if s else None,
            "semantic": _semantic_score(rec),
            "lexical": _to_float(rec.get("lexical_score")),
            "dsp": _to_float(rec.get("dsp_score")),
        }
        candidates.append(item)
    # Interleave the two channels by App rank. Matched_queries retains the original order evidence.
    candidates.sort(key=lambda c: (min(c["app_ranks"].values()), -len(c["channels_hit"]),
                                   "smart" not in c["channels_hit"]))
    for rank, candidate in enumerate(candidates, 1):
        candidate["rank"] = rank
    smart_added = sum(aid in pools["smart"] and aid not in chosen_ord for aid in selected)
    return {"candidates": candidates, "summary": {
        "total_candidates": len(candidates), "target_total": n + m,
        "ordinary_selected": len(selected) - smart_added, "smart_unique_added": smart_added,
        "dual_channel_overlaps": sum(len(c["channels_hit"]) == 2 for c in candidates),
        "backfill": backfill, "ordinary_pool_size": len(ordinary), "smart_pool_size": len(smart),
    }}


def _semantic_score(record):
    score = record.get("semantic_score")
    return _to_float(score if score is not None else record.get("clap_score"))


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
    if (type(ordinary_top) is not int or type(smart_top) is not int
            or not 0 <= ordinary_top <= 250 or not 0 <= smart_top <= 250
            or (ordinary_percent is not None and (type(ordinary_percent) not in (int, float)
                                                   or not 0 < ordinary_percent <= 100))
            or not math.isfinite(refinement_timeout) or refinement_timeout <= 0 or workers < 1):
        raise FnWaveBridgeError("invalid_options", "Check top counts (0–250), percent (0–100], workers and timeout.")
    if filters_json is not None:
        try:
            filters = json.loads(filters_json)
        except (ValueError, TypeError):
            filters = None
        if not isinstance(filters, dict) or not all(isinstance(v, dict) for v in filters.values()):
            raise FnWaveBridgeError("invalid_filters", "Use a JSON object of filter rules.")
    if database_ids is not None and (not isinstance(database_ids, list) or not database_ids
                                     or not all(type(i) is int and i > 0 for i in database_ids)):
        raise FnWaveBridgeError("invalid_scope", "Use one or more positive database IDs.")
    ord_q = _dedupe_queries(ordinary_queries) if ordinary_top or ordinary_percent else []
    smt_q = _dedupe_queries(smart_queries) if smart_top else []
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
                ordinary_percent=None if is_smart else ordinary_percent,
            )
        except (FnWaveBridgeError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            if not isinstance(exc, FnWaveBridgeError):
                exc = FnWaveBridgeError("invalid_data", "Check filter values and the FnWave response.")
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

    completed = any(row["ok"] for row in ordered_results if row)
    partial = bool(errors or any(row.get("warning") for row in ordered_results if row))
    return {
        "ok": completed,
        "status": ("failed" if not completed else "partial" if partial else
                   "success" if fused["candidates"] else "no_matches"),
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
                "smart": run.get("smart"),
                "refining": run.get("refining"),
                "index_coverage": run.get("index_coverage"),
                "semantic_hits": run.get("semantic_hits"),
                "search_revision": run.get("search_revision"),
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

    lines.append("Status: " + payload["status"])
    for run in payload["runs"]:
        error = run.get("error") or {}
        for notice in (error.get("code"), run.get("warning")):
            if notice:
                lines.append(f"- {run['mode']} / {_clean_text(run['query'])} — {_clean_text(notice)}")
        if (run.get("index_coverage") or {}).get("incomplete"):
            lines.append("- Incomplete index coverage")
        if run.get("smart") and run["returned"] and not run.get("semantic_hits"):
            lines.append("- No semantic scores returned")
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
        name = _clean_text(item.get("name")).replace("|", "/")
        path = _clean_text(item.get("path"), limit=500).replace("|", "/").replace("`", "'")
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
    if args.asset_id is not None and args.asset_id <= 0:
        raise FnWaveBridgeError("invalid_asset", "Expected a positive asset ID.")
    if any(i <= 0 for i in args.database_ids or ()):
        raise FnWaveBridgeError("invalid_scope", "Expected positive database IDs.")
    source = "file" if args.file is not None else "daw" if args.daw else "asset"
    params = [("top", str(max(1, min(100, args.top))))]
    params.extend(("databaseIds", str(i)) for i in dict.fromkeys(args.database_ids or []))
    path = None
    if source == "file":
        path = Path(args.file).expanduser()
        if path.suffix.lower() not in QUERY_EXTENSIONS:
            raise FnWaveBridgeError("unsupported_audio", "Choose a local audio file such as WAV, AIFF or FLAC.")
        try:
            if not path.is_file():
                raise FnWaveBridgeError("invalid_audio", "Choose an existing regular audio file.")
            if not 0 < path.stat().st_size <= MAX_AUDIO_BYTES:
                raise FnWaveBridgeError("invalid_audio_size", "Audio must be nonempty and at most 128 MiB.")
        except OSError as exc:
            raise FnWaveBridgeError("invalid_audio", "Cannot access the audio file.") from exc
    conn = resolve_connection(url=args.url, token=args.token, discovery_file=Path(args.bridge_file) if args.bridge_file else None)
    legacy = source == "asset" and args.mode == "hybrid"
    with ExitStack() as stack:
        options: dict[str, Any] = {}
        if legacy:
            route = f"/sound-library/assets/{args.asset_id}/similar"
        else:
            route = "/sound-library/similar/query"
            options["method"] = "POST"
            params.extend([("source", source), ("mode", args.mode)])
            if path is not None:
                params.append(("extension", path.suffix.lower()))
                try:
                    options["audio"] = stack.enter_context(path.open("rb"))
                except OSError as exc:
                    raise FnWaveBridgeError("invalid_audio", "Cannot open this audio file.") from exc
            elif source == "asset":
                params.append(("assetId", str(args.asset_id)))
            elif args.daw != "selected":
                params.append(("host", args.daw))
        url = conn["baseUrl"] + route + "?" + urllib.parse.urlencode(params)
        status, _headers, data = _http_json(url, token=conn["token"], timeout=120.0, **options)
    if status >= 400:
        if not legacy and (status == 405 or (status == 404 and data == {"detail": "Not Found"})
                           or (status == 403 and "agent_route_forbidden" in str(data))):
            raise FnWaveBridgeError("similar_unsupported", "Update FnWave to a build supporting extended Find Similar.", status=status)
        raise FnWaveBridgeError("similar_failed", f"HTTP {status}", status=status, details=data)
    if not isinstance(data, dict) or not isinstance(data.get("records"), list):
        raise FnWaveBridgeError("invalid_response", "Missing Find Similar results.")
    if not legacy and (data.get("mode") != args.mode or data.get("source") != source):
        raise FnWaveBridgeError("invalid_response", "FnWave did not confirm the requested source and mode.")
    records = data["records"]
    candidates = []
    for idx, rec in enumerate(records, start=1):
        item = _summarize_record(rec)
        item["rank"] = idx
        item["scores"] = {
            "final": _record_primary_score(rec),
            "semantic": _semantic_score(rec),
            "structure": _to_float(rec.get("structure_score")),
            "dsp": _to_float(rec.get("dsp_score")),
        }
        if args.mode == "dsp" and (item["scores"]["dsp"] is None or rec.get("match_mode") != "dsp_match"):
            raise FnWaveBridgeError("invalid_response", "Expected DSP-only matches.")
        candidates.append(item)
    if source == "asset":
        seed = _summarize_record(data.get("asset") or data.get("query") or {"id": args.asset_id})
    else:
        seed = dict(data.get("query") or {})
        if path is not None:
            seed["name"] = path.name
    return {
        "ok": True,
        "seed": seed,
        "mode": args.mode,
        "source": source,
        "host": data.get("host"),
        "notice": data.get("notice"),
        "total": len(candidates),
        "index_coverage": data.get("index_coverage"),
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
        try:
            raw_spec = Path(args.spec_file).read_text(encoding="utf-8-sig")
        except (OSError, ValueError) as exc:
            raise FnWaveBridgeError("invalid_batch_spec", "Cannot read batch spec.") from exc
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

    for i, obj in enumerate(slots, 1):
        def invalid(key):
            raise FnWaveBridgeError("invalid_batch_spec", f"Slot {i}: invalid {key}.")
        if not isinstance(obj, dict):
            invalid("object")
        for key in ("name", "slot", "query", "folder_prefix"):
            if key in obj and (not isinstance(obj[key], str) or not obj[key].strip()):
                invalid(key)
        for key in ("ordinary_queries", "smart_queries"):
            if key in obj and (not isinstance(obj[key], list)
                               or not all(isinstance(q, str) and q.strip() for q in obj[key])):
                invalid(key)
        for key in ("include_primary_smart", "backfill"):
            if key in obj and type(obj[key]) is not bool:
                invalid(key)
        for key in ("ordinary_top", "smart_top"):
            if key in obj and type(obj[key]) is not int:
                invalid(key)
        if "filters" in obj and not isinstance(obj["filters"], dict):
            invalid("filters")
        if "database_ids" in obj and (not isinstance(obj["database_ids"], list) or not obj["database_ids"]):
            invalid("database_ids")
        if not any(obj.get(k) for k in ("query", "ordinary_queries", "smart_queries")):
            invalid("query")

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
        "ok": any(item["result"]["ok"] for item in slot_results),
        "status": ("failed" if not any(item["result"]["ok"] for item in slot_results)
                   else "partial" if any(item["result"]["status"] in ("partial", "failed") for item in slot_results)
                   else "no_matches" if all(item["result"]["status"] == "no_matches" for item in slot_results)
                   else "success"),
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

    sim = sub.add_parser("similar", parents=[sub_common], help="Find similar sounds from a library asset, local file or DAW selection.")
    seed = sim.add_mutually_exclusive_group(required=True)
    seed.add_argument("asset_id", type=int, nargs="?", help="Seed sound asset ID.")
    seed.add_argument("--file", metavar="AUDIO", help="Local audio file up to 128 MiB. No library import.")
    seed.add_argument("--daw", nargs="?", const="selected", choices=("selected", "reaper", "ableton"),
                      help="Read the current selection, optionally requiring the named host.")
    sim.add_argument("--mode", choices=("hybrid", "dsp"), default="hybrid",
                     help="Use hybrid matching (default) or DSP alone without AI ranking.")
    sim.add_argument("--top", type=int, default=10, help="Number of similar sounds to return (default: 10).")
    sim.add_argument("--database-ids", type=int, nargs="+", default=None, help="Restrict search to database IDs.")

    def _add_search_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--compact", action="store_true", help="Omit paths, folders, notes, library names and summaries.")
        p.add_argument("--ordinary-top", type=int, default=DEFAULT_ORDINARY_TOP, help="Top N ordinary search results (default: 5).")
        p.add_argument("--ordinary-percent", type=float, default=None, help="Replaces ordinary-top with a percentage of each App result snapshot.")
        p.add_argument("--smart-top", type=int, default=DEFAULT_SMART_TOP, help="Top N smart search results (default: 10).")
        p.add_argument("--no-backfill", action="store_true", help="Do not backfill duplicates when ordinary and smart overlap.")
        p.add_argument("--database-ids", type=int, nargs="+", default=None, help="Restrict search to specific database IDs.")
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

    if getattr(args, "compact", False):
        for slot in result.get("slots", [{"result": result}]):
            for item in slot["result"]["candidates"]:
                for field in ("path", "folder", "note", "library", "summary"):
                    item.pop(field, None)
    if args.format == "markdown" and args.command in {"search", "batch"}:
        print(_format_markdown(result))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
