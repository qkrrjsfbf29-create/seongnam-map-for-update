#!/usr/bin/env python3
"""Geocode a staging snapshot with bounded requests; never publish the live feed."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from audit_recovery import rehearse
from store_integrity import clear_masked_coordinates, coordinate_pair, has_masked_address, match_text, publication_errors


def geocode_address(address: str, key: str) -> tuple[tuple[float, float] | None, str]:
    if has_masked_address(address):
        return None, "redacted_address"
    url = "https://dapi.kakao.com/v2/local/search/address.json?" + urlencode({"query": address})
    request = Request(url, headers={"Authorization": "KakaoAK " + key})
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except HTTPError as exc:
        if exc.code in (400, 404):
            return None, "not_found"
        # Never include credentials, request headers or the response body in logs.
        raise RuntimeError(f"Kakao HTTP {exc.code}; stopped without publishing.") from None
    if not isinstance(payload.get("documents"), list):
        raise RuntimeError("Invalid Kakao response; stopped without publishing.")
    for document in payload["documents"]:
        region = (document.get("road_address") or document.get("address") or {}).get("region_2depth_name", "")
        point = coordinate_pair({"lat": document.get("y"), "lng": document.get("x")})
        if point and region.startswith("\uc131\ub0a8\uc2dc") and 37.25 <= point[0] <= 37.55 and 126.95 <= point[1] <= 127.30:
            return point, "geocoded"
    return None, "not_found" if not payload.get("documents") else "outside_seongnam"


def geocode_missing(stores: list[dict], key: str, max_requests: int, workers: int,
                    checkpoint, lookup=geocode_address) -> dict:
    clear_masked_coordinates(stores)
    groups = {}
    for store in stores:
        address = match_text(store.get("address"))
        if coordinate_pair(store) is None and address and not has_masked_address(address):
            groups.setdefault(address, []).append(store)
    addresses = iter(list(groups)[:max_requests])
    statistics = {"uniqueMissingAddresses": len(groups), "requestsCompleted": 0,
                  "rowsGeocoded": 0, "notFoundAddresses": 0, "fatalError": None}

    def lookup_throttled(address):
        result = lookup(address, key)
        time.sleep(0.25)
        return result

    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {}

        def submit_one():
            address = next(addresses, None)
            if address is not None:
                pending[pool.submit(lookup_throttled, address)] = address

        for _ in range(workers):
            submit_one()
        while pending:
            completed, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in completed:
                address = pending.pop(future)
                statistics["requestsCompleted"] += 1
                try:
                    point, status = future.result()
                except Exception as exc:
                    statistics["fatalError"] = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
                    continue
                for store in groups[address]:
                    store["geocodingStatus"] = status
                    if point is not None:
                        store["lat"], store["lng"] = point
                        statistics["rowsGeocoded"] += 1
                if point is None:
                    statistics["notFoundAddresses"] += 1
            if statistics["requestsCompleted"] % 100 < len(completed) or not pending:
                checkpoint(statistics)
            if not statistics["fatalError"]:
                for _ in completed:
                    submit_one()
    statistics["budgetExhausted"] = statistics["requestsCompleted"] < len(groups)
    checkpoint(statistics)
    return statistics


def save_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    temporary.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--current", required=True, type=Path)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--max-requests", type=int, default=10000)
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=4)
    args = parser.parse_args()
    if not 0 <= args.max_requests <= 10000:
        parser.error("Request budget must be between 0 and 10000.")
    if args.output_dir.resolve() in {args.current.resolve().parent, args.baseline.resolve().parent}:
        parser.error("Use a separate staging directory.")
    key = os.getenv("KAKAO_REST_API_KEY", "")
    if not key:
        parser.error("KAKAO_REST_API_KEY is required.")
    current_bytes, baseline_bytes = args.current.read_bytes(), args.baseline.read_bytes()
    current, baseline = json.loads(current_bytes), json.loads(baseline_bytes)
    candidate, report = rehearse(current, baseline)
    report["inputSHA256"] = hashlib.sha256(current_bytes).hexdigest()
    report["baselineSHA256"] = hashlib.sha256(baseline_bytes).hexdigest()
    args.output_dir.mkdir(parents=True, exist_ok=True)

    def checkpoint(statistics):
        count = sum(coordinate_pair(s) is not None for s in candidate["stores"])
        candidate["metadata"]["geocodedCount"] = count
        candidate["metadata"]["generatedAt"] = datetime.now(timezone.utc).isoformat()
        report.update(statistics, coordinatesAfter=count, missingCoordinates=len(candidate["stores"]) - count,
                      errors=publication_errors(candidate["stores"], baseline["stores"]),
                      status="staged_not_published")
        save_json(args.output_dir / "stores.candidate.json", candidate)
        save_json(args.output_dir / "recovery-report.json", report)
        print(f"Completed {statistics['requestsCompleted']} requests; {count} rows have coordinates.", flush=True)

    checkpoint({"requestsCompleted": 0})
    statistics = geocode_missing(candidate["stores"], key, args.max_requests, args.workers, checkpoint)
    summary = {k: v for k, v in report.items() if k not in {"idMigrations", "excludedStoreIds"}}
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as output:
            output.write("## Staged geocoding, not published\n\n```json\n" + json.dumps(summary, indent=2) + "\n```\n")
    return 2 if report["errors"] or statistics["fatalError"] or statistics["budgetExhausted"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
