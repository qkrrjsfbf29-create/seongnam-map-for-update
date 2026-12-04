#!/usr/bin/env python3
"""Validate a geocoding artifact and prepare local publication files without API calls."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from collections import Counter
from pathlib import Path

from store_integrity import clear_masked_coordinates, coordinate_pair, filter_map_stores, merge_favorite_aliases, preserve_store_ids, publication_errors
from update_stores import SOURCE_FIELDS, write_outputs


def prepare_publication(candidate: dict, report: dict, source: dict, baseline: dict) -> tuple[dict, dict]:
    expected, excluded = filter_map_stores(copy.deepcopy(source["stores"]))
    identity = preserve_store_ids(expected, baseline["stores"])
    if len(candidate["stores"]) != len(expected):
        raise ValueError("Candidate row count differs from the filtered official source.")
    if any(any(actual.get(k) != original.get(k) for k in SOURCE_FIELDS)
           for actual, original in zip(candidate["stores"], expected)):
        raise ValueError("Candidate merchant IDs or official source fields changed.")
    if report.get("idMigrations") != identity["migrations"]:
        raise ValueError("Favorite migration mapping does not match the pinned snapshots.")
    for key in ("datasetDate", "endpointPath"):
        if candidate["metadata"].get(key) != source["metadata"].get(key):
            raise ValueError(f"Candidate metadata differs from source: {key}.")
    if report.get("fatalError") or report.get("budgetExhausted"):
        raise ValueError("Geocoding run was incomplete.")

    clean = copy.deepcopy(candidate)
    cleared = clear_masked_coordinates(clean["stores"])
    errors = publication_errors(clean["stores"], baseline["stores"])
    if errors:
        raise ValueError("Publication validation failed: " + "; ".join(errors))
    coordinates = sum(coordinate_pair(s) is not None for s in clean["stores"])
    clean["metadata"].update(totalCount=len(expected), geocodedCount=coordinates,
                             sourceRowCount=len(source["stores"]), excludedRowCount=len(excluded))
    clean["metadata"]["favoriteIdAliases"] = merge_favorite_aliases(
        clean["stores"], [snapshot.get("metadata", {}).get("favoriteIdAliases", {})
                          for snapshot in (source, baseline)], identity["migrations"])
    summary = copy.deepcopy(report)
    summary.update(status="validated_not_published", coordinatesBeforeFinalValidation=report["coordinatesAfter"],
                   maskedCoordinatesCleared=cleared, coordinatesAfter=coordinates,
                   missingCoordinates=len(expected) - coordinates, errors=[])
    summary["favoriteAliases"] = len(clean["metadata"]["favoriteIdAliases"])
    summary["missingCoordinateReasons"] = dict(Counter(
        s.get("geocodingStatus", "unknown") for s in clean["stores"] if coordinate_pair(s) is None))
    return clean, summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parent.parent
    protected = {repo, repo / "data"} | {p.resolve().parent for p in (args.candidate, args.report, args.source, args.baseline)}
    if args.output_dir.resolve() in protected:
        parser.error("Use a separate staging output directory; live and input files must remain untouched.")
    source_bytes, baseline_bytes = args.source.read_bytes(), args.baseline.read_bytes()
    source, baseline = json.loads(source_bytes), json.loads(baseline_bytes)
    report = json.loads(args.report.read_text(encoding="utf-8"))
    if hashlib.sha256(source_bytes).hexdigest() != report["inputSHA256"]:
        raise ValueError("Official snapshot checksum mismatch.")
    if hashlib.sha256(baseline_bytes).hexdigest() != report["baselineSHA256"]:
        raise ValueError("Baseline snapshot checksum mismatch.")
    candidate_bytes = args.candidate.read_bytes()
    clean, summary = prepare_publication(json.loads(candidate_bytes), report, source, baseline)
    summary["geocodingCandidateSHA256"] = hashlib.sha256(candidate_bytes).hexdigest()
    write_outputs(args.output_dir, source["metadata"]["datasetDate"], source["metadata"]["endpointPath"],
                  clean["stores"], source_stores=source["stores"],
                  favorite_aliases=clean["metadata"]["favoriteIdAliases"])
    summary["validatedFeedSHA256"] = hashlib.sha256((args.output_dir / "stores.json").read_bytes()).hexdigest()
    (args.output_dir / "recovery-report.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k not in {"idMigrations", "excludedStoreIds"}}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
