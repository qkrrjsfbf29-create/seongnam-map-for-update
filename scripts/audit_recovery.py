#!/usr/bin/env python3
"""Offline recovery rehearsal. Never writes the live feed or calls an API."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from store_integrity import clear_masked_coordinates, coordinate_cache, coordinate_pair, filter_map_stores, match_text, preserve_store_ids, publication_errors
from update_stores import SOURCE_CONTENT_FIELDS, row_signature


def rehearse(current: dict, baseline: dict) -> tuple[dict, dict]:
    current_date = datetime.strptime(current["metadata"]["datasetDate"].replace("-", ""), "%Y%m%d").date()
    baseline_date = datetime.strptime(baseline["metadata"]["datasetDate"].replace("-", ""), "%Y%m%d").date()
    if baseline_date > current_date:
        raise ValueError("Baseline is newer than the current source.")
    candidate = copy.deepcopy(current)
    stores, excluded = filter_map_stores(candidate["stores"])
    candidate["stores"] = stores
    cleared_masked_coordinates = clear_masked_coordinates(stores)
    previous = baseline["stores"]
    cache = coordinate_cache(previous + current["stores"])
    recovered = 0
    for store in stores:
        if coordinate_pair(store) is None and match_text(store.get("address")) in cache:
            store["lat"], store["lng"] = cache[match_text(store["address"])]
            store["geocodingStatus"] = "cached"
            recovered += 1
    identity = preserve_store_ids(stores, previous)
    count = sum(coordinate_pair(s) is not None for s in stores)
    old_count = sum(coordinate_pair(s) is not None for s in previous)
    errors = publication_errors(stores, previous)
    # Keep the official source fields byte-for-byte as strings, including addresses.
    fields = ("name", "category", "postalCode", "address", "referenceDate")
    original_included, _ = filter_map_stores(current["stores"])
    assert len(stores) + len(excluded) == len(current["stores"])
    assert all(all(a.get(f) == b.get(f) for f in fields) for a, b in zip(stores, original_included))
    candidate["metadata"].update(
        totalCount=len(stores), sourceRowCount=len(current["stores"]), excludedRowCount=len(excluded),
        sourceFingerprint=row_signature(current["stores"], SOURCE_CONTENT_FIELDS),
        categories=sorted({s["category"] for s in stores if s.get("category")}),
    )
    candidate["metadata"]["geocodedCount"] = count
    candidate["metadata"]["generatedAt"] = datetime.now(timezone.utc).isoformat()
    report = {
        "status": "blocked" if errors else "requires_manual_review",
        "sourceDate": current["metadata"]["datasetDate"],
        "stores": len(stores),
        "sourceRows": len(current["stores"]),
        "excludedTaxiRows": len(excluded),
        "excludedTaxiCoordinates": sum(coordinate_pair(s) is not None for s in excluded),
        "excludedStoreIds": [s["id"] for s in excluded],
        "maskedCoordinatesCleared": cleared_masked_coordinates,
        "coordinatesBefore": sum(coordinate_pair(s) is not None for s in current["stores"]),
        "coordinatesRecovered": recovered,
        "coordinatesAfter": count,
        "minimumCoordinates": max(int(old_count * 0.95), 25000),
        "missingCoordinates": len(stores) - count,
        "idsPreserved": identity["preserved"],
        "ambiguousIdentityRows": identity["ambiguous"],
        "idChanges": len(identity["migrations"]),
        "errors": errors,
        "androidFavoriteMigrationRequired": bool(identity["migrations"]),
        "note": "No live files changed. Changed IDs need client migration for favorites saved against the damaged feed.",
        "idMigrations": identity["migrations"],
    }
    return candidate, report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--current", required=True, type=Path)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    output = args.output_dir.resolve()
    if output in {args.current.resolve().parent, args.baseline.resolve().parent}:
        parser.error("Use a separate staging directory, not an input feed directory.")
    current_bytes, baseline_bytes = args.current.read_bytes(), args.baseline.read_bytes()
    current, baseline = json.loads(current_bytes), json.loads(baseline_bytes)
    current_date = datetime.strptime(current["metadata"]["datasetDate"].replace("-", ""), "%Y%m%d").date()
    baseline_date = datetime.strptime(baseline["metadata"]["datasetDate"].replace("-", ""), "%Y%m%d").date()
    if baseline_date > current_date:
        parser.error("Baseline is newer than the current source.")
    candidate, report = rehearse(current, baseline)
    report["inputSHA256"] = hashlib.sha256(current_bytes).hexdigest()
    report["baselineSHA256"] = hashlib.sha256(baseline_bytes).hexdigest()
    output.mkdir(parents=True, exist_ok=True)
    (output / "stores.candidate.json").write_text(json.dumps(candidate, ensure_ascii=False) + "\n", encoding="utf-8")
    (output / "recovery-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k not in {"idMigrations", "excludedStoreIds"}},
                     ensure_ascii=False, indent=2))
    return 2 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
