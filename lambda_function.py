import json
import os
import ssl
import traceback
from datetime import datetime, timezone

import redis


DEFAULT_EMPTY_LEADERBOARD = {
    "updated": None,
    "entries": [],
}

MAX_LEADERBOARD_ENTRIES = 500


def _required_env(name: str) -> str:
    value = os.getenv(name)
    if value:
        return value
    raise RuntimeError(f"Missing required environment variable: {name}")


def _cors_headers() -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Headers": "Content-Type,X-Submission-Hostname,X-Geekbench-Single,X-Geekbench-Multi",
        "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
    }


def _response(status_code: int, body) -> dict:
    if isinstance(body, (dict, list)):
        payload = json.dumps(body)
    else:
        payload = body
    return {
        "statusCode": status_code,
        "headers": _cors_headers(),
        "body": payload,
        "isBase64Encoded": False,
    }


def _redis_client() -> redis.Redis:
    host = _required_env("REDIS_HOST")
    port = int(_required_env("REDIS_PORT"))
    username = _required_env("REDIS_USERNAME")
    password = _required_env("REDIS_PASSWORD")
    use_ssl = os.getenv("REDIS_SSL", "true").lower() == "true"
    cert_reqs_mode = os.getenv("REDIS_SSL_CERT_REQS", "required").lower()
    cert_reqs = ssl.CERT_NONE if cert_reqs_mode == "none" else ssl.CERT_REQUIRED

    client = redis.Redis(
        host=host,
        port=port,
        username=username,
        password=password,
        decode_responses=True,
        ssl=use_ssl,
        ssl_cert_reqs=cert_reqs,
        socket_connect_timeout=5,
        socket_timeout=5,
        retry_on_timeout=True,
    )
    client.ping()
    return client


def _parse_event_body(event: dict) -> dict:
    body = event.get("body", "{}")
    if isinstance(body, dict):
        return body
    if event.get("isBase64Encoded"):
        import base64

        body = base64.b64decode(body).decode("utf-8")
    return json.loads(body or "{}")


def _header_value(headers: dict, name: str) -> str:
    value = headers.get(name, "")
    if isinstance(value, list):
        return value[0] if value else ""
    return value or ""


def _header_int(headers: dict, name: str) -> int:
    value = _header_value(headers, name)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _build_entry_from_raw(raw_result: dict, hostname: str, gb_single: int, gb_multi: int) -> dict:
    """Convert a raw torture-bench JSON result into a leaderboard entry."""
    plat = raw_result.get("platform", {})
    cfg = raw_result.get("config", {})
    modules_list = raw_result.get("modules", [])

    modules_dict = {}
    cop_warnings = []
    for mod in modules_list:
        entry = {"score": mod.get("score", 0)}
        if mod.get("ops_per_sec") is not None:
            entry["ops_per_sec"] = mod["ops_per_sec"]
        if mod.get("flags"):
            entry["flags"] = mod["flags"]
        if mod.get("coprocessor_suspected"):
            entry["coprocessor"] = True
            cop_warnings.append(mod["name"])
        modules_dict[mod["name"]] = entry

    chain_hash = str(raw_result.get("chain_proof_hash", "")).replace("0x", "")[:16]

    ram_gb = plat.get("ram_gb", 0)
    if not ram_gb and plat.get("ram_bytes"):
        ram_gb = round(plat["ram_bytes"] / (1024 * 1024 * 1024), 1)

    return {
        "total_score": raw_result.get("composite_score", 0),
        "cpu": plat.get("cpu", "unknown"),
        "cores": plat.get("logical_cores", 0),
        "ram_gb": ram_gb,
        "arch": plat.get("arch", "unknown"),
        "os": plat.get("os", "unknown"),
        "hostname": hostname or plat.get("hostname", "unknown"),
        "timestamp": raw_result.get("timestamp", _now_iso()),
        "duration": cfg.get("duration_sec", 0),
        "verdict": raw_result.get("verdict", "UNKNOWN"),
        "code_hash": chain_hash,
        "chain_proof": chain_hash,
        "modules": modules_dict,
        "coprocessor_warnings": cop_warnings,
        "geekbench_single": gb_single,
        "geekbench_multi": gb_multi,
    }


def _handle_submit(client, key, payload, headers):
    """Handle an individual submission: merge into existing leaderboard."""
    raw_result = payload.get("raw_result")
    if not raw_result or not isinstance(raw_result, dict):
        return _response(400, {"message": "Missing or invalid 'raw_result' in submission"})

    if "modules" not in raw_result:
        return _response(400, {"message": "'raw_result' must contain 'modules' array"})

    hostname = payload.get("hostname") or _header_value(headers, "x-submission-hostname")
    gb_single = _header_int(headers, "x-geekbench-single")
    gb_multi = _header_int(headers, "x-geekbench-multi")

    new_entry = _build_entry_from_raw(raw_result, hostname, gb_single, gb_multi)

    # Read current leaderboard
    raw = client.get(key)
    if raw:
        leaderboard = json.loads(raw)
        if not isinstance(leaderboard, dict):
            leaderboard = DEFAULT_EMPTY_LEADERBOARD.copy()
    else:
        leaderboard = DEFAULT_EMPTY_LEADERBOARD.copy()

    entries = leaderboard.get("entries", [])
    entries.append(new_entry)

    # Sort by score descending, assign ranks, cap size
    entries.sort(key=lambda e: e.get("total_score", 0), reverse=True)
    entries = entries[:MAX_LEADERBOARD_ENTRIES]
    for i, entry in enumerate(entries, 1):
        entry["rank"] = i

    leaderboard["entries"] = entries
    leaderboard["updated"] = _now_iso()

    client.set(key, json.dumps(leaderboard))

    return _response(200, {
        "message": "ok",
        "stored": True,
        "rank": new_entry.get("rank"),
        "total_entries": len(entries),
    })


def lambda_handler(event, context):
    method = (event or {}).get("httpMethod", "GET").upper()
    headers = (event or {}).get("headers", {}) or {}
    # Normalize header keys to lowercase
    headers = {k.lower(): v for k, v in headers.items()}
    key = os.getenv("REDIS_LEADERBOARD_KEY", "leaderboard")

    print("method=", method)

    if method == "OPTIONS":
        return _response(200, {"ok": True})

    try:
        client = _redis_client()
    except Exception as exc:
        print("redis_connect_error=", repr(exc))
        print(traceback.format_exc())
        return _response(
            500,
            {
                "message": "Redis connection failed",
                "error": str(exc),
            },
        )

    try:
        if method == "GET":
            raw = client.get(key)
            if not raw:
                return _response(200, DEFAULT_EMPTY_LEADERBOARD)

            data = json.loads(raw)
            if not isinstance(data, dict):
                return _response(200, DEFAULT_EMPTY_LEADERBOARD)
            data.setdefault("updated", None)
            data.setdefault("entries", [])
            return _response(200, data)

        if method == "POST":
            payload = _parse_event_body(event or {})

            # New flow: individual submission with action="submit"
            if payload.get("action") == "submit":
                return _handle_submit(client, key, payload, headers)

            # Legacy flow: full leaderboard replacement
            client.set(key, json.dumps(payload))
            return _response(200, {"message": "ok", "stored": True})

        return _response(405, {"message": "Method not allowed"})
    except Exception as exc:
        print("handler_error=", repr(exc))
        print(traceback.format_exc())
        return _response(
            500,
            {
                "message": "Internal server error",
                "error": str(exc),
            },
        )
