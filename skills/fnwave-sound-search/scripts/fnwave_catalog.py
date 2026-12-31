#!/usr/bin/env python3
"""FnWave plugin and project client for explicitly configured local App API sessions.

The normal sound bridge cannot access these endpoints. Use the desktop workflow
when no App session was explicitly provided. Never read the shell's credentials.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.parse import urlencode
import uuid

from fnwave_search import FnWaveBridgeError as Error, _http_json, loopback_url

HOSTS = {"reaper": "com.cockos.reaper", "ableton": "com.ableton.live"}
PROJECTS = "/project-library/projects"
LIVE = "/plugins/ableton"
PLUGIN_FIELDS = ("id", "name", "creator", "format", "function", "category", "favorite", "description")
PROJECT_FIELDS = ("name", "path", "host_product_id", "format", "folder_name", "tags", "modified",
                  "health", "track_count", "missing_count", "preview_status")
DESKTOP = "Use FnWave’s Plugins or Projects panel with desktop control. Sound Bridge only supports sounds."


class App:
    def __init__(self):
        origin = os.environ.get("FNWAVE_APP_URL", "").strip()
        self._token = os.environ.get("FNWAVE_APP_TOKEN", "").strip()
        if not origin or not self._token:
            raise Error("desktop_required", DESKTOP)
        self.origin = loopback_url(origin)

    def call(self, path, *, params=None, body=None, revision=""):
        url = self.origin + path
        if params:
            url += "?" + urlencode(params)
        status, _, data = _http_json(url, token=self._token, revision=revision, timeout=60,
                                     method="GET" if body is None else "POST", body=body)
        if status in (401, 403):
            raise Error("app_access_denied", DESKTOP, status=status)
        if status == 409:
            raise Error("stale_selection", "Selection or host changed. Inspect FnWave before continuing.", status=status)
        if status >= 400:
            raise Error("app_http_error", f"App returned HTTP {status}.", status=status)
        if not isinstance(data, dict):
            raise Error("invalid_response", "Unexpected response from FnWave.")
        return data


def project_rows(app, query):
    data = app.call(PROJECTS, params={"q": query})
    return data["projects"]


def pick(record, fields):
    return {k: record[k] for k in fields if k in record}


def plugin_catalog(app, host):
    rows = app.call("/plugins", params={"catalogOnly": "true"})["plugins"]
    if host == "ableton":
        rows = [r for r in rows if r["source"] == "third-party" and r["format"] not in ("JS", "REAPER")]
        rows += app.call(LIVE + "/stock", params={"refresh": "false"})["plugins"]
    return {r["id"]: pick(r, PLUGIN_FIELDS) for r in rows if not r.get("hidden")}


def search_plugins(app, args):
    result = app.call("/plugins/search", body={"query": args.query, "host": args.host,
                                              "fastOnly": args.fast, "includeHidden": False})
    ids = result["pluginIds"]
    catalog = plugin_catalog(app, args.host) if ids else {}
    rows = [catalog[key] for key in ids if key in catalog]
    missing = len(ids) - len(rows)
    return {"ok": True, "host": args.host, "mode": result["mode"],
            "degraded": bool(result.get("degraded") or missing), "unresolved": missing,
            "total": len(rows), "plugins": rows[:args.top]}


def selection(app, host):
    sel = app.call("/host-connections")["selection"]
    if (not sel.get("ready") or sel.get("productId") != HOSTS[host]
            or not all(sel.get(k) for k in ("revision", "instanceId", "stateToken"))):
        raise Error("host_not_ready", "Check the selected host and its connection in FnWave.")
    return sel


def preview_or_consume(origin, args, facts, description):
    """Keep only a fingerprint in an exclusive, short-lived, single-use temp receipt."""
    data = json.dumps([origin, args.command, facts], sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256(data.encode()).hexdigest()
    key = uuid.UUID(args.confirm).hex if args.confirm else uuid.uuid4().hex
    path = Path(tempfile.gettempdir()) / ("fnwave-action-" + key)
    if not args.confirm:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            stream.write(fingerprint)
        return {"ok": True, "status": "preview", "requestId": key, "expiresInSeconds": 120,
                "action": args.command, **description}
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size != 64:
            raise ValueError()
        age = time.time() - path.stat().st_mtime
        saved = path.read_text(encoding="ascii")
        path.unlink()  # Claim once, including on mismatch. Never retry a dispatched write.
    except (OSError, ValueError):
        raise Error("invalid_preview", "Preview missing or already consumed. Verify the current App state.")
    if not 0 <= age <= 120 or saved != fingerprint:
        raise Error("stale_preview", "Preview expired or target changed. Nothing dispatched.")
    return None


def dispatch(app, path, body, revision=""):
    try:
        return app.call(path, body=body, revision=revision)
    except Error as exc:
        raise Error("dispatch_unconfirmed", "Check FnWave and the host. Do not retry automatically.",
                    status=exc.status, details={"requestId": body["requestId"], "cause": exc.code}) from exc


def import_plugin(app, args):
    host = args.host
    if host == "ableton":
        # The catalog load endpoint cannot bind an external preview to the selected track.
        raise Error("desktop_required", "Use the FnWave Plugins panel and verify the Live destination.")
    plugin = plugin_catalog(app, host).get(args.plugin_id)
    if not plugin:
        raise Error("plugin_not_found", "Select an exact ID from the visible host catalog.")
    sel = selection(app, host)
    revision = sel["revision"]
    target = app.call("/plugins/target", params={"pluginId": args.plugin_id}, revision=revision)
    if target.get("kind") != args.target_kind:
        raise Error("target_kind_mismatch", "Select the requested track, item or new-track destination in FnWave.")
    required = ["bridgeSession", "projectInstance", "trackGuid"]
    if args.target_kind == "item":
        required += ["itemGuid", "takeGuid"]
    label = pick(target, ("projectName", "trackName", "kind", "itemName"))
    route = "/plugins/import"
    body = {"target": target, "pluginIds": [args.plugin_id]}
    if not all(target.get(field) for field in required):
        raise Error("invalid_target", "FnWave could not identify the destination.")
    preview = preview_or_consume(app.origin, args, [plugin, sel, target],
                                 {"plugin": plugin, "host": host, "target": label})
    if preview:
        return preview
    body["requestId"] = args.confirm
    result = dispatch(app, route, body, revision)
    items = result.get("items") or []
    matched = (str(result.get("requestId", "")).replace("-", "").lower() == args.confirm
               and len(items) == 1 and isinstance(items[0], dict) and items[0].get("pluginId") == args.plugin_id)
    if matched and items[0].get("instance") and args.target_kind != "new-track":
        instance = items[0]["instance"]
        matched = (instance.get("trackRef") == target["trackGuid"]
                   and instance.get("documentRef") == target["projectInstance"]
                   and instance.get("session") == target["bridgeSession"]
                   and (args.target_kind != "item" or instance.get("takeRef") == target["takeGuid"]))
    ok = matched and result.get("status") == "completed" and items[0].get("status") == "inserted"
    return {"ok": ok, "status": "inserted" if ok else "unconfirmed", "requestId": args.confirm,
            "receipt_status": result.get("status"), "plugin": plugin, "host": host, "target": label}


def open_project(app, args):
    rows = [row for row in project_rows(app, "") if row["path"] == args.path]
    if len(rows) != 1 or Path(args.path).suffix.lower() not in (".rpp", ".als"):
        raise Error("project_not_found", "Use the exact path of one imported RPP or ALS project.")
    row = rows[0]
    facts = pick(row, ("path", "format", "host_product_id", "file_identity", "modified_ts"))
    preview = preview_or_consume(app.origin, args, facts, {"project": pick(row, PROJECT_FIELDS)})
    if preview:
        return preview
    result = dispatch(app, PROJECTS + "/open", {"path": args.path, "requestId": args.confirm})
    state = result.get("openState")
    if not state and result.get("method") == "system" and result.get("ok"):
        state = "sent_to_system"
    receipt = str(result.get("requestId") or "").replace("-", "").lower()
    if result.get("path") != args.path or (state != "sent_to_system" and receipt != args.confirm):
        state = "unconfirmed"
    return {"ok": bool(result.get("ok")) and state in ("confirmed", "sent_to_system"),
            "status": state or "unconfirmed", "path": args.path, "requestId": args.confirm}


def request_id(value):
    try:
        return uuid.UUID(value).hex
    except ValueError:
        raise argparse.ArgumentTypeError("Expected the preview request ID.")


def parser():
    cli = argparse.ArgumentParser(description="FnWave plugin and project actions for authorized App sessions.")
    sub = cli.add_subparsers(dest="command", required=True)
    plugins = sub.add_parser("plugins", help="Search imported plugins")
    plugins.add_argument("-q", "--query", required=True)
    plugins.add_argument("--fast", action="store_true", help="Ask the App for fast lexical search only")
    projects = sub.add_parser("projects", help="Find imported projects")
    projects.add_argument("-q", "--query", default="")
    for cmd in (plugins, projects):
        cmd.add_argument("--top", type=int, default=10)
    insert = sub.add_parser("plugin-import", help="Preview insertion of one catalog ID")
    insert.add_argument("plugin_id")
    insert.add_argument("--target-kind", choices=("track", "item", "new-track"), default="track")
    for cmd in (plugins, insert):
        cmd.add_argument("--host", choices=tuple(HOSTS), required=True)
    launch = sub.add_parser("project-open", help="Preview opening an imported project")
    launch.add_argument("path")
    for cmd in (insert, launch):
        cmd.add_argument("--confirm", type=request_id, help="Consume a verified preview ID once")
    status = sub.add_parser("project-status", help="Check an existing Live open request")
    status.add_argument("request_id", type=request_id)
    return cli


def execute(app, args):
    if args.command in ("plugins", "projects"):
        if not 1 <= args.top <= 100:
            raise Error("invalid_top", "Choose 1 to 100 results.")
        if args.command == "plugins":
            if not args.query.strip() or len(args.query) > 240:
                raise Error("invalid_query", "Enter a plugin query of 1 to 240 characters.")
            return search_plugins(app, args)
        rows = project_rows(app, args.query)
        return {"ok": True, "total": len(rows), "projects": [pick(r, PROJECT_FIELDS) for r in rows[:args.top]]}
    if args.command == "plugin-import":
        return import_plugin(app, args)
    if args.command == "project-open":
        return open_project(app, args)
    result = app.call(PROJECTS + "/open-status/" + args.request_id)
    if str(result.get("requestId", "")).replace("-", "").lower() != args.request_id:
        raise Error("invalid_response", "Unmatched Live receipt.")
    return pick(result, ("requestId", "path", "ok", "openState"))


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = execute(App(), args)
    except Error as exc:
        result = exc.to_dict()
    except (KeyError, ValueError, TypeError, OSError, AttributeError):
        result = Error("incomplete_operation", "Check FnWave and the host before any further action.").to_dict()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
