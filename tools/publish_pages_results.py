#!/usr/bin/env python3
"""Publish torture-bench JSON results to the leaderboard API (Redis-backed).

Can also optionally update local snapshot files for development.
"""

from __future__ import annotations

import argparse
import json
import platform
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import requests
except ImportError:
    print("requests not installed, installing...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "requests"])
    import requests


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HISTORY = REPO_ROOT / "docs" / "data" / "history.json"
DEFAULT_LATEST = REPO_ROOT / "docs" / "data" / "latest.json"
DEFAULT_RUNS_DIR = REPO_ROOT / "docs" / "data" / "runs"
DEFAULT_LEADERBOARD = REPO_ROOT / "docs" / "data" / "leaderboard.json"

# API endpoint for Redis backend
API_URL = "https://jz2hl8gpvb.execute-api.us-west-1.amazonaws.com/prod/leaderboard"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def compact_timestamp(value: str) -> str:
    cleaned = re.sub(r"[^0-9TtZz]", "", value)
    cleaned = cleaned.replace("T", "t").replace("Z", "z")
    return cleaned.lower() or "run"


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "run"


def read_json(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return fallback
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")


def git_value(args: list[str]) -> str | None:
    try:
        output = subprocess.check_output(["git", *args], cwd=REPO_ROOT, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        return None
    value = output.decode("utf-8", errors="replace").strip()
    return value or None


def default_label(benchmark: dict[str, Any]) -> str:
    cpu = benchmark.get("platform", {}).get("cpu") or "unknown-cpu"
    hostname = platform.node() or "unknown-host"
    return f"{cpu} @ {hostname}"


def build_record(benchmark: dict[str, Any], args: argparse.Namespace, raw_name: str) -> dict[str, Any]:
    timestamp = benchmark.get("timestamp") or now_iso()
    label = args.label or default_label(benchmark)
    chain_hash = str(benchmark.get("chain_proof_hash") or "").replace("0x", "")[:12] or "chain"
    run_id = f"{compact_timestamp(timestamp)}-{slugify(label)[:48]}-{chain_hash}"

    platform_info = benchmark.get("platform", {})
    config = benchmark.get("config", {})
    modules = benchmark.get("modules", [])

    return {
        "id": run_id,
        "label": label,
        "timestamp": timestamp,
        "source": args.source,
        "notes": args.notes or "",
        "host": {
            "hostname": platform.node() or "unknown-host",
        },
        "repo": {
            "branch": args.branch or git_value(["rev-parse", "--abbrev-ref", "HEAD"]),
            "commit": args.commit or git_value(["rev-parse", "HEAD"]),
            "remote": args.repo_url or git_value(["config", "--get", "remote.origin.url"]),
        },
        "platform": platform_info,
        "config": config,
        "summary": {
            "torture_bench_version": benchmark.get("torture_bench_version"),
            "composite_score": benchmark.get("composite_score"),
            "coprocessor_warnings": benchmark.get("coprocessor_warnings"),
            "verdict": benchmark.get("verdict"),
            "chain_proof_hash": benchmark.get("chain_proof_hash"),
            "initial_seed": benchmark.get("initial_seed"),
        },
        "modules": modules,
        "geekbench": {
            "single": args.geekbench_single or 0,
            "multi": args.geekbench_multi or 0,
        },
        "links": {
            "raw_json": f"data/runs/{raw_name}",
        },
    }


def upsert_run(history: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    runs = [run for run in history.get("runs", []) if run.get("id") != record["id"]]
    runs.append(record)
    runs.sort(key=lambda run: run.get("timestamp") or "")
    return {
        "schema_version": 1,
        "generated_at": now_iso(),
        "runs": runs,
    }


def build_leaderboard(history: dict[str, Any]) -> dict[str, Any]:
    """Convert history runs into the leaderboard format used by the static dashboard."""
    entries = []
    for run in history.get("runs", []):
        plat = run.get("platform", {})
        summ = run.get("summary", {})
        cfg = run.get("config", {})
        modules_list = run.get("modules", [])
        modules_dict: dict[str, dict[str, Any]] = {}
        for mod in modules_list:
            mod_entry: dict[str, Any] = {"score": mod.get("score", 0)}
            if mod.get("ops_per_sec") is not None:
                mod_entry["ops_per_sec"] = mod["ops_per_sec"]
            if mod.get("flags"):
                mod_entry["flags"] = mod["flags"]
            if mod.get("coprocessor_suspected"):
                mod_entry["coprocessor"] = True
            modules_dict[mod["name"]] = mod_entry
        cop_warnings = []
        for mod in modules_list:
            if mod.get("coprocessor_suspected"):
                cop_warnings.append(mod["name"])
        entries.append(
            {
                "total_score": summ.get("composite_score", 0),
                "cpu": plat.get("cpu", "unknown"),
                "cores": plat.get("logical_cores", 0),
                "ram_gb": plat.get("ram_gb", 0),
                "arch": plat.get("arch", "unknown"),
                "os": plat.get("os", "unknown"),
                "hostname": run.get("host", {}).get("hostname", "unknown"),
                "timestamp": run.get("timestamp", ""),
                "duration": cfg.get("duration_sec", 0),
                "verdict": summ.get("verdict", "UNKNOWN"),
                "code_hash": str(summ.get("chain_proof_hash", "")).replace("0x", "")[:16],
                "chain_proof": str(summ.get("chain_proof_hash", "")).replace("0x", "")[:16],
                "modules": modules_dict,
                "coprocessor_warnings": cop_warnings,
                "geekbench_single": run.get("geekbench", {}).get("single", 0),
                "geekbench_multi": run.get("geekbench", {}).get("multi", 0),
            }
        )
    entries.sort(key=lambda e: e["total_score"], reverse=True)
    for i, entry in enumerate(entries, 1):
        entry["rank"] = i
    return {
        "updated": now_iso(),
        "entries": entries,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Submit a torture-bench JSON result to the leaderboard API."
    )
    parser.add_argument("--input", required=True, help="Path to a torture-bench JSON file.")
    parser.add_argument("--label", help="Friendly label for the run.")
    parser.add_argument("--source", default="local", help="Where the run came from (default: local).")
    parser.add_argument("--notes", help="Optional note stored with the run.")
    parser.add_argument("--branch", help="Override detected git branch.")
    parser.add_argument("--commit", help="Override detected git commit SHA.")
    parser.add_argument("--repo-url", help="Override detected git remote URL.")
    parser.add_argument("--geekbench-single", type=int, default=0, help="Optional Geekbench 6 single-core score.")
    parser.add_argument("--geekbench-multi", type=int, default=0, help="Optional Geekbench 6 multi-core score.")
    parser.add_argument("--local-snapshot", action="store_true", help="Also update local docs/data snapshot files.")
    parser.add_argument("--history", default=str(DEFAULT_HISTORY), help="Path to docs/data/history.json.")
    parser.add_argument("--latest", default=str(DEFAULT_LATEST), help="Path to docs/data/latest.json.")
    parser.add_argument(
        "--runs-dir",
        default=str(DEFAULT_RUNS_DIR),
        help="Directory where raw benchmark JSON files are copied.",
    )
    parser.add_argument(
        "--leaderboard",
        default=str(DEFAULT_LEADERBOARD),
        help="Path to docs/data/leaderboard.json.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    input_path = Path(args.input).resolve()
    history_path = Path(args.history).resolve()
    latest_path = Path(args.latest).resolve()
    runs_dir = Path(args.runs_dir).resolve()
    leaderboard_path = Path(args.leaderboard).resolve()

    benchmark = read_json(input_path, None)
    if not isinstance(benchmark, dict) or "modules" not in benchmark:
        print(f"error: {input_path} does not look like a torture-bench JSON result", file=sys.stderr)
        return 1

    hostname = args.label or platform.node() or "unknown"

    # Submit to Redis API
    submission = {
        "action": "submit",
        "raw_result": benchmark,
        "hostname": hostname,
    }
    submit_failed = False
    try:
        headers = {
            "Content-Type": "application/json",
            "X-Submission-Hostname": hostname,
            "X-Geekbench-Single": str(args.geekbench_single),
            "X-Geekbench-Multi": str(args.geekbench_multi),
        }
        response = requests.post(API_URL, json=submission, headers=headers, timeout=15)
        response.raise_for_status()
        result = response.json()
        print(f"Published to leaderboard API: rank={result.get('rank')}, total={result.get('total_entries')}")
    except requests.RequestException as e:
        print(f"Failed to publish to API: {e}", file=sys.stderr)
        submit_failed = True

    # Optionally update local snapshot files (for development/publishing)
    if args.local_snapshot:
        timestamp = benchmark.get("timestamp") or now_iso()
        raw_name = f"{compact_timestamp(timestamp)}-{slugify(hostname)[:48]}.json"
        runs_dir.mkdir(parents=True, exist_ok=True)
        raw_target = runs_dir / raw_name
        shutil.copy2(input_path, raw_target)

        record = build_record(benchmark, args, raw_target.name)
        history = read_json(history_path, {"schema_version": 1, "generated_at": None, "runs": []})
        history = upsert_run(history, record)

        write_json(history_path, history)
        write_json(latest_path, record)

        leaderboard = build_leaderboard(history)
        write_json(leaderboard_path, leaderboard)

        print(f"Local snapshot updated: {raw_target}")

    print(
        f"Submitted: {hostname} | "
        f"composite={benchmark.get('composite_score')} | "
        f"verdict={benchmark.get('verdict')}"
    )
    return 1 if submit_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
