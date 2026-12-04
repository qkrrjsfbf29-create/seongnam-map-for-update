"""Conservative matching and publication checks shared by refresh and recovery."""
from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict
from typing import Any


def match_text(value: Any) -> str:
    # Only whitespace and Unicode composition; retain building, floor and unit.
    return " ".join(unicodedata.normalize("NFC", str(value or "")).split())


def has_masked_address(address: Any) -> bool:
    return any(mask in match_text(address) for mask in ("*", "\uff0a", "\u25cf"))


def clear_masked_coordinates(stores: list[dict]) -> int:
    cleared = 0
    for store in stores:
        if has_masked_address(store.get("address")):
            cleared += coordinate_pair(store) is not None
            store.update(lat=None, lng=None, geocodingStatus="redacted_address")
    return cleared


def is_unlocatable_taxi(store: dict) -> bool:
    category = match_text(store.get("category")).replace(" ", "")
    if category not in {"\ud0dd\uc2dc", "\uac1c\uc778\ud0dd\uc2dc", "\ubc95\uc778\ud0dd\uc2dc"}:
        return False
    address = match_text(store.get("address"))
    # Masked addresses are not locations, even if an API returned a road centroid.
    if not address or has_masked_address(address):
        return True
    return not re.search(
        r"(?:\ub85c|\uae38|\ub3d9|\ub9ac|\uac00|\uc74d|\uba74)\s*(?:\uc0b0\s*)?\d+(?:-\d+)?(?=$|\s|[,.(])",
        address,
    )


def filter_map_stores(stores: list[dict]) -> tuple[list[dict], list[dict]]:
    included, excluded = [], []
    for store in stores:
        (excluded if is_unlocatable_taxi(store) else included).append(store)
    return included, excluded


def coordinate_pair(store: dict) -> tuple[float, float] | None:
    try:
        if isinstance(store.get("lat"), bool) or isinstance(store.get("lng"), bool):
            return None
        lat, lng = float(store["lat"]), float(store["lng"])
    except (KeyError, TypeError, ValueError):
        return None
    if math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180:
        return lat, lng
    return None


def coordinate_cache(stores: list[dict]) -> dict[str, tuple[float, float]]:
    candidates = defaultdict(set)
    for store in stores:
        if is_unlocatable_taxi(store) or has_masked_address(store.get("address")):
            continue
        address, coordinate = match_text(store.get("address")), coordinate_pair(store)
        if address and coordinate is not None:
            candidates[address].add(coordinate)
    # A conflict is not resolved by file order or by averaging coordinates.
    return {address: next(iter(points)) for address, points in candidates.items() if len(points) == 1}


def identity_key(store: dict) -> tuple[str, str]:
    return match_text(store.get("name")), match_text(store.get("address"))


def preserve_store_ids(stores: list[dict], previous: list[dict]) -> dict:
    old_groups, new_groups = defaultdict(list), defaultdict(list)
    for store in previous:
        old_groups[identity_key(store)].append(store)
    for store in stores:
        new_groups[identity_key(store)].append(store)
    migrations, preserved, ambiguous = [], 0, 0
    for key, current in new_groups.items():
        old = old_groups.get(key, [])
        if not all(key) or not old:
            continue
        if len(old) != 1 or len(current) != 1:
            ambiguous += len(current)
            continue
        before, after = old[0], current[0]
        if not before.get("id"):
            continue
        if after["id"] != before["id"]:
            migrations.append({"from": after["id"], "to": before["id"]})
        after["id"] = before["id"]
        preserved += 1
    return {"preserved": preserved, "ambiguous": ambiguous, "migrations": migrations}


def merge_favorite_aliases(stores: list[dict], histories: list[dict], migrations: list[dict]) -> dict[str, str]:
    live_ids = {s["id"] for s in stores}
    links = {}
    entries = [(key, value) for history in histories if isinstance(history, dict)
               for key, value in history.items()]
    entries.extend((m.get("from"), m.get("to")) for m in migrations)
    for old, new in entries:
        if not isinstance(old, str) or not isinstance(new, str) or not old or not new or old == new:
            continue
        # A live merchant ID must never be redirected to another merchant.
        if old in live_ids:
            continue
        if old in links and links[old] != new:
            raise ValueError("Conflicting favorite ID aliases.")
        links[old] = new
    result = {}
    for old in sorted(links):
        target, visited = old, set()
        while target not in live_ids and target in links and target not in visited:
            visited.add(target)
            target = links[target]
        if target in live_ids:
            result[old] = target
    return result


def publication_errors(stores: list[dict], previous: list[dict], minimum_coordinates: int = 25000) -> list[str]:
    errors = []
    ids = [s.get("id") for s in stores]
    if any(not isinstance(value, str) or not value for value in ids):
        errors.append("Missing or invalid merchant ID.")
    if len(set(str(value) for value in ids)) != len(ids):
        errors.append("Duplicate merchant IDs.")
    if any(has_masked_address(s.get("address")) and coordinate_pair(s) is not None for s in stores):
        errors.append("Masked addresses must not have map coordinates.")
    coordinates = sum(coordinate_pair(s) is not None for s in stores)
    previous_coordinates = sum(coordinate_pair(s) is not None for s in previous)
    minimum = max(int(previous_coordinates * 0.95), minimum_coordinates)
    if coordinates < minimum:
        errors.append(f"Coordinate coverage fell: {coordinates}; required at least {minimum}.")
    minimum_stores = max(int(len(previous) * 0.9), 1)
    if len(stores) < minimum_stores:
        errors.append(f"Merchant count fell: {len(stores)}; required at least {minimum_stores}.")
    for store in stores:
        if (store.get("lat") is not None or store.get("lng") is not None) and coordinate_pair(store) is None:
            errors.append("Invalid or incomplete coordinates.")
            break
    old_ids = {s.get("id"): identity_key(s) for s in previous}
    if any(s.get("id") in old_ids and identity_key(s) != old_ids[s["id"]] for s in stores):
        errors.append("An existing merchant ID was assigned to a different name/address.")
    return errors
