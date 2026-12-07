#!/usr/bin/env python3
"""Build public Seongnam child allowance merchant data.

Rows are fetched from data.go.kr. Existing coordinates in stores.json/stores.csv
are reused, and only newly missing addresses are geocoded with Kakao Local API.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import unquote, urlencode
from urllib.request import Request, urlopen

from store_integrity import coordinate_cache, filter_map_stores, has_masked_address, match_text, merge_favorite_aliases, preserve_store_ids, publication_errors
from kakao_places import eligible as place_eligible, geocode_place

OAS_URL = "https://infuser.odcloud.kr/oas/docs?namespace=15129267/v1"
API_HOST = "https://api.odcloud.kr/api"
STALE_AFTER_DAYS = 180
KST = timezone(timedelta(hours=9))
LATEST_DATASET_RE = re.compile(r"_(20\d{6})$")
MIN_PUBLISH_COORDINATES = 25000
MAX_GEOCODE_PER_RUN = int(os.getenv("MAX_GEOCODE_PER_RUN", "500"))

COL_SEQUENCE = "연번"
COL_NAME = "가맹점명"
COL_CATEGORY = "업종명"
COL_POSTAL_CODE = "우편번호"
COL_ADDRESS = "소재지주소"
COL_REFERENCE_DATE = "제공기준일자"
COL_LATITUDE = "위도"
COL_LONGITUDE = "경도"
DATASET_NAME = "경기도 성남시_아동수당 가맹점 현황"
APP_NOTICE = "공공데이터와 지오코딩 결과는 실제 결제 가능 여부와 다를 수 있습니다. 이용 전 가맹점 확인이 필요합니다."


def request_json(url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
    request = Request(url, headers=headers or {})
    with urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode("utf-8"))


def newest_dataset_path(oas: dict[str, Any]) -> tuple[str, str]:
    candidates: list[tuple[str, str]] = []
    for path, methods in oas.get("paths", {}).items():
        summary = methods.get("get", {}).get("summary", "")
        match = LATEST_DATASET_RE.search(summary)
        if match:
            date = match.group(1)
            datetime.strptime(date, "%Y%m%d")
            candidates.append((date, path))
    if not candidates:
        raise RuntimeError("No dated public data endpoint found in OAS document.")
    return max(candidates, key=lambda item: item[0])


def fetch_public_data(service_key: str, per_page: int = 1000) -> tuple[str, str, list[dict[str, Any]]]:
    dataset_date, path = newest_dataset_path(request_json(OAS_URL))
    rows: list[dict[str, Any]] = []
    page = 1
    total_count: int | None = None
    service_key = unquote(service_key)

    while total_count is None or len(rows) < total_count:
        query = urlencode({"page": page, "perPage": per_page, "returnType": "JSON", "serviceKey": service_key})
        payload = request_json(f"{API_HOST}{path}?{query}")
        batch = payload.get("data")
        if "totalCount" not in payload or not isinstance(batch, list) or not batch:
            raise RuntimeError(f"Missing or invalid public data on page {page} for {dataset_date}.")
        page_total = int(payload["totalCount"])
        if (total_count is not None and page_total != total_count) or len(rows) + len(batch) > page_total:
            raise RuntimeError(f"Inconsistent public data row count on page {page} for {dataset_date}.")
        total_count = page_total
        rows.extend(batch)
        page += 1

    return dataset_date, path, rows


def clean_text(value: Any) -> str:
    return str(value or "").strip()


def stable_id(name: str, category: str, postal_code: str, address: str, sequence: str = "") -> str:
    raw = "|".join([sequence, name, category, postal_code, address])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def normalize_row(row: dict[str, Any]) -> dict[str, Any]:
    sequence = clean_text(row.get(COL_SEQUENCE))
    name = clean_text(row.get(COL_NAME))
    category = clean_text(row.get(COL_CATEGORY))
    postal_code = clean_text(row.get(COL_POSTAL_CODE))
    address = clean_text(row.get(COL_ADDRESS))
    reference_date = clean_text(row.get(COL_REFERENCE_DATE))
    return {
        "id": stable_id(name, category, postal_code, address, sequence),
        "name": name,
        "category": category,
        "postalCode": postal_code,
        "address": address,
        "referenceDate": reference_date,
        "lat": None,
        "lng": None,
        "geocodingStatus": "missing",
    }


def as_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def first_present(*values: Any) -> Any:
    for value in values:
        if value not in (None, ""):
            return value
    return None


def load_coordinate_cache(paths: list[Path]) -> dict[str, tuple[float, float]]:
    candidates: list[dict[str, Any]] = []
    for path in paths:
        if not path.exists():
            continue
        if path.suffix.lower() == ".json":
            payload = json.loads(path.read_text(encoding="utf-8"))
            stores = payload if isinstance(payload, list) else payload.get("stores", [])
            for store in stores:
                address = clean_text(store.get("address") or store.get(COL_ADDRESS))
                lat = as_float(first_present(store.get("lat"), store.get("latitude"), store.get(COL_LATITUDE)))
                lng = as_float(first_present(store.get("lng"), store.get("longitude"), store.get(COL_LONGITUDE)))
                if address and lat is not None and lng is not None:
                    candidates.append({"address": address, "lat": lat, "lng": lng,
                                       "category": store.get("category") or store.get(COL_CATEGORY)})
        elif path.suffix.lower() == ".csv":
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                for row in csv.DictReader(handle):
                    address = clean_text(row.get("address") or row.get(COL_ADDRESS))
                    lat = as_float(first_present(row.get("lat"), row.get("latitude"), row.get(COL_LATITUDE)))
                    lng = as_float(first_present(row.get("lng"), row.get("longitude"), row.get(COL_LONGITUDE)))
                    if address and lat is not None and lng is not None:
                        candidates.append({"address": address, "lat": lat, "lng": lng,
                                           "category": row.get("category") or row.get(COL_CATEGORY)})
    return coordinate_cache(candidates)


def geocode_kakao(address: str, rest_api_key: str) -> tuple[float, float] | None:
    query = urlencode({"query": address})
    headers = {"Authorization": f"KakaoAK {rest_api_key}"}
    try:
        payload = request_json(f"https://dapi.kakao.com/v2/local/search/address.json?{query}", headers)
    except HTTPError as exc:
        if exc.code in (400, 404):
            return None
        raise
    documents = payload.get("documents", [])
    if not documents:
        return None
    first = documents[0]
    return float(first["y"]), float(first["x"])


def enrich_coordinates(
    stores: list[dict[str, Any]],
    cache: dict[str, tuple[float, float]],
    delay: float,
    max_geocode: int,
) -> int:
    kakao_rest_api_key = os.getenv("KAKAO_REST_API_KEY", "")
    geocoded = 0
    attempted = 0
    for store in stores:
        address = store["address"]
        if has_masked_address(address):
            store.update(lat=None, lng=None, geocodingStatus="redacted_address")
            continue
        key = match_text(address)
        if key in cache:
            store["lat"], store["lng"] = cache[key]
            store["geocodingStatus"] = "cached"
            continue
        if not kakao_rest_api_key:
            store["geocodingStatus"] = "needs_geocoding"
            continue
        if attempted >= max_geocode:
            store["geocodingStatus"] = "needs_geocoding"
            continue
        attempted += 1
        result = geocode_kakao(address, kakao_rest_api_key)
        if result:
            store["lat"], store["lng"] = result
            store["geocodingStatus"] = "geocoded"
            cache[key] = result
            geocoded += 1
        else:
            store["geocodingStatus"] = "not_found"
            if attempted < max_geocode and place_eligible(store):
                time.sleep(delay)
                attempted += 1
                point, status, _ = geocode_place(store, kakao_rest_api_key)
                store["geocodingStatus"] = status
                if point is not None:
                    store["lat"], store["lng"] = point
                    geocoded += 1
                # Do not share a name-verified result with unrelated merchants.
        time.sleep(delay)
    return geocoded


def row_signature(stores: list[dict[str, Any]], fields: tuple[str, ...]) -> str:
    # Sort serialized rows so API ordering does not affect the result. Keep duplicates.
    rows = sorted(json.dumps([store.get(field) for field in fields], ensure_ascii=False) for store in stores)
    return hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()


SOURCE_FIELDS = ("id", "name", "category", "postalCode", "address", "referenceDate")
SOURCE_CONTENT_FIELDS = SOURCE_FIELDS[1:]
MAP_FIELDS = SOURCE_FIELDS + ("lat", "lng")


def parse_reference_date(value: str):
    for format in ("%Y%m%d", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(value, format).date()
            if parsed.strftime(format) == value:
                return parsed
        except ValueError:
            pass
    raise ValueError(f"Invalid source reference date: {value!r}")


def report_source_check(previous: dict[str, Any] | None, dataset_date: str, endpoint_path: str,
                        stores: list[dict[str, Any]]) -> str:
    reference_day = parse_reference_date(dataset_date)
    age_days = (datetime.now(KST).date() - reference_day).days
    if age_days < 0:
        raise RuntimeError(f"Public dataset has a future reference date: {dataset_date}.")

    fingerprint = row_signature(stores, SOURCE_CONTENT_FIELDS)
    previous_fingerprint = (
        previous["metadata"].get("sourceFingerprint")
        or row_signature(previous["stores"], SOURCE_CONTENT_FIELDS)
    ) if previous else None
    previous_date = previous["metadata"]["datasetDate"] if previous else None
    previous_day = parse_reference_date(previous_date) if previous_date else None
    if previous_day and reference_day < previous_day:
        raise RuntimeError(f"Public dataset regressed from {previous_date} to {dataset_date}.")

    if not previous_date:
        status = "first_snapshot"
    elif reference_day > previous_day:
        status = "new_reference_date"
    elif fingerprint != previous_fingerprint:
        status = "same_date_source_changed"
    else:
        status = "source_unchanged"

    message = (
        f"Source check: {status}; previous date: {previous_date or '-'}; "
        f"source date: {dataset_date}; age: {age_days} days; endpoint: {endpoint_path}; "
        f"rows: {len(stores)}; SHA-256: {fingerprint}"
    )
    print(message)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(f"## Source check\n\n```text\n{message}\n```\n")
    if age_days >= STALE_AFTER_DAYS:
        print(f"::warning::Public dataset reference date is {age_days} days old ({dataset_date}).")
    return status


def write_outputs(output_dir: Path, dataset_date: str, endpoint_path: str, stores: list[dict[str, Any]],
                  *, source_stores: list[dict[str, Any]] | None = None,
                  favorite_aliases: dict[str, str] | None = None) -> None:
    source_stores = stores if source_stores is None else source_stores
    output_dir.mkdir(parents=True, exist_ok=True)
    generated_at = datetime.now(timezone.utc).isoformat()
    geocoded_count = sum(1 for store in stores if store["lat"] is not None and store["lng"] is not None)
    categories = sorted({store["category"] for store in stores if store["category"]})
    payload = {
        "metadata": {
            "source": "data.go.kr",
            "provider": "Gyeonggi-do Seongnam-si; original merchant data provided by Shinhan Card",
            "dataset": DATASET_NAME,
            "datasetDate": dataset_date,
            "endpointPath": endpoint_path,
            "generatedAt": generated_at,
            "totalCount": len(stores),
            "sourceRowCount": len(source_stores),
            "excludedRowCount": len(source_stores) - len(stores),
            "sourceFingerprint": row_signature(source_stores, SOURCE_CONTENT_FIELDS),
            "favoriteIdAliases": favorite_aliases or {},
            "geocodedCount": geocoded_count,
            "categories": categories,
            "notice": APP_NOTICE,
        },
        "stores": stores,
    }
    (output_dir / "stores.json").write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    with (output_dir / "stores.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        fieldnames = ["id", "name", "category", "postalCode", "address", "referenceDate", "lat", "lng", "geocodingStatus"]
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(stores)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Update Seongnam child allowance merchant data.")
    parser.add_argument("--output-dir", default=".", type=Path)
    parser.add_argument("--geocode-delay", default=0.12, type=float)
    parser.add_argument("--max-geocode", default=MAX_GEOCODE_PER_RUN, type=int)
    parser.add_argument("--recovery-baseline", type=Path,
                        help="Optional reviewed last-known-good JSON for coordinates and merchant IDs.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    service_key = os.getenv("DATA_GO_KR_API_KEY")
    if not service_key:
        print("DATA_GO_KR_API_KEY is required.", file=sys.stderr)
        return 2
    dataset_date, endpoint_path, raw_rows = fetch_public_data(service_key)
    source_stores = [normalize_row(row) for row in raw_rows]
    stores, excluded = filter_map_stores(source_stores)
    print(f"Map filter: {len(excluded)} taxis with incomplete or masked addresses excluded.")
    previous_path = args.output_dir / "stores.json"
    previous = json.loads(previous_path.read_text(encoding="utf-8")) if previous_path.exists() else None
    baseline_path = getattr(args, "recovery_baseline", None)
    baseline = json.loads(baseline_path.read_text(encoding="utf-8")) if baseline_path else previous
    migrations = []
    if baseline:
        if parse_reference_date(baseline["metadata"]["datasetDate"]) > parse_reference_date(dataset_date):
            raise RuntimeError("Recovery baseline is newer than the source.")
        identity = preserve_store_ids(stores, baseline["stores"])
        migrations = identity["migrations"]
        print(f"Identity check: {identity['preserved']} preserved; {identity['ambiguous']} ambiguous.")
    status = report_source_check(previous, dataset_date, endpoint_path, source_stores)
    cache_paths = [args.output_dir / "stores.json", args.output_dir / "stores.csv"]
    if baseline_path:
        cache_paths.append(baseline_path)
    cache = load_coordinate_cache(cache_paths)
    geocoded = enrich_coordinates(stores, cache, args.geocode_delay, args.max_geocode)
    errors = publication_errors(stores, (baseline or {}).get("stores", []), MIN_PUBLISH_COORDINATES)
    if previous and baseline_path:
        # IDs are deliberately restored from the good baseline, not the damaged snapshot.
        errors.extend(publication_errors(stores, previous["stores"], MIN_PUBLISH_COORDINATES))
    if errors:
        raise RuntimeError("Publication blocked before writing outputs: " + "; ".join(errors))
    favorite_aliases = merge_favorite_aliases(
        stores, [(snapshot or {}).get("metadata", {}).get("favoriteIdAliases", {})
                 for snapshot in (baseline, previous)], migrations)
    if (status == "source_unchanged"
            and previous["metadata"].get("favoriteIdAliases", {}) == favorite_aliases
            and previous["metadata"].get("endpointPath") == endpoint_path
            and (args.output_dir / "stores.csv").is_file()
            and row_signature(previous["stores"], MAP_FIELDS) == row_signature(stores, MAP_FIELDS)):
        print("Publication: skipped (source and map coordinates unchanged).")
        publication_summary("skipped; generatedAt preserved")
        return 0

    write_outputs(args.output_dir, dataset_date, endpoint_path, stores, source_stores=source_stores,
                  favorite_aliases=favorite_aliases)
    print("Publication: rebuilt app data.")
    publication_summary("rebuilt; generatedAt is the build time, not the source date")
    coordinate_count = sum(1 for store in stores if store["lat"] is not None and store["lng"] is not None)
    print(f"Updated {len(stores)} stores from dataset {dataset_date}; {coordinate_count} have coordinates; {geocoded} newly geocoded.")
    return 0


def publication_summary(message: str) -> None:
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as summary:
            summary.write(f"\nPublication: {message}.\n")


if __name__ == "__main__":
    raise SystemExit(main())
