#!/usr/bin/env python3
"""Resume a validated address run with strict, audited place-name matches."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from finalize_recovery import prepare_publication
from geocode_recovery import save_json
from kakao_places import eligible, geocode_place
from store_integrity import coordinate_pair, match_text, publication_errors


def recover_missing_places(stores, key, max_requests, workers, checkpoint, lookup=geocode_place):
    groups = {}
    audit = []
    for store in stores:
        if coordinate_pair(store) is not None or store.get("geocodingStatus") != "not_found":
            continue
        if not eligible(store):
            audit.append({"storeIds": [store["id"]], "status": "keyword_unverifiable_address"})
            store["geocodingStatus"] = "keyword_unverifiable_address"
            continue
        identity = (match_text(store["name"]), match_text(store["address"]))
        groups.setdefault(identity, []).append(store)
    statistics = {"eligibleGroups": len(groups), "requestsCompleted": 0, "rowsRecovered": 0,
                  "fatalError": None, "budgetExhausted": True}
    identities = iter(list(groups)[:max_requests])

    def query(identity):
        result = lookup(groups[identity][0], key)
        time.sleep(0.25)
        return result

    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {}

        def submit_one():
            identity = next(identities, None)
            if identity is not None:
                pending[pool.submit(query, identity)] = identity

        for _ in range(workers):
            submit_one()
        while pending:
            completed, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in completed:
                identity = pending.pop(future)
                statistics["requestsCompleted"] += 1
                try:
                    point, status, evidence = future.result()
                except Exception:
                    statistics["fatalError"] = "Keyword API request failed; review the checkpoint."
                    audit.append({"storeIds": [s["id"] for s in groups[identity]], "status": "keyword_request_failed"})
                    continue
                audit.append({"storeIds": [s["id"] for s in groups[identity]], "sourceName": identity[0],
                              "sourceAddress": identity[1], "status": status, **evidence})
                for store in groups[identity]:
                    store["geocodingStatus"] = status
                    if point is not None:
                        store["lat"], store["lng"] = point
                        statistics["rowsRecovered"] += 1
            if statistics["requestsCompleted"] % 100 < len(completed) or not pending:
                checkpoint(statistics, audit)
            if not statistics["fatalError"]:
                for _ in completed:
                    submit_one()
    statistics["budgetExhausted"] = statistics["requestsCompleted"] < len(groups)
    statistics["outcomes"] = dict(Counter(a["status"] for a in audit))
    checkpoint(statistics, audit)
    return statistics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("candidate", "report", "source", "baseline", "output-dir"):
        parser.add_argument("--" + flag, type=Path, required=True)
    parser.add_argument("--max-requests", type=int, default=3000)
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=4)
    args = parser.parse_args()
    if not 0 <= args.max_requests <= 5000:
        parser.error("Request budget must be between 0 and 5000.")
    repo = Path(__file__).resolve().parent.parent
    protected = {repo, repo / "data"} | {p.resolve().parent for p in (args.candidate, args.report, args.source, args.baseline)}
    if args.output_dir.resolve() in protected:
        parser.error("Use a separate staging directory.")
    key = os.getenv("KAKAO_REST_API_KEY", "")
    if not key:
        parser.error("KAKAO_REST_API_KEY is required.")
    report = json.loads(args.report.read_bytes())
    source_bytes, baseline_bytes = args.source.read_bytes(), args.baseline.read_bytes()
    if (hashlib.sha256(source_bytes).hexdigest() != report["inputSHA256"] or
            hashlib.sha256(baseline_bytes).hexdigest() != report["baselineSHA256"]):
        raise ValueError("Pinned snapshot checksum mismatch.")
    source, baseline = json.loads(source_bytes), json.loads(baseline_bytes)
    candidate, report = prepare_publication(json.loads(args.candidate.read_bytes()), report, source, baseline)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    before = sum(coordinate_pair(s) is not None for s in candidate["stores"])

    def checkpoint(statistics, audit):
        count = sum(coordinate_pair(s) is not None for s in candidate["stores"])
        candidate["metadata"]["geocodedCount"] = count
        report.update(keywordRecovery=dict(statistics, coordinatesBefore=before), coordinatesAfter=count,
                      missingCoordinates=len(candidate["stores"]) - count, status="staged_not_published",
                      fatalError=statistics.get("fatalError"), budgetExhausted=statistics.get("budgetExhausted", True),
                      errors=publication_errors(candidate["stores"], baseline["stores"]))
        save_json(args.output_dir / "stores.candidate.json", candidate)
        save_json(args.output_dir / "recovery-report.json", report)
        save_json(args.output_dir / "keyword-audit.json", {"results": audit})
        print(f"Keyword requests {statistics['requestsCompleted']}; recovered {statistics['rowsRecovered']}; coordinates {count}", flush=True)

    result = recover_missing_places(candidate["stores"], key, args.max_requests, args.workers, checkpoint)
    print(json.dumps(result, indent=2), flush=True)
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as output:
            output.write("## Strict name/address recovery (staged only)\n```json\n" + json.dumps(result, indent=2) + "\n```\n")
    return 2 if result["fatalError"] or result["budgetExhausted"] or report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
