"""Conservative place-name fallback; never substitute a different address."""
from __future__ import annotations

import json
import re
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from store_integrity import coordinate_pair, has_masked_address, match_text

CITY = "\uc131\ub0a8\uc2dc"
ADDRESS = re.compile(
    r"^(?:\uacbd\uae30|\uacbd\uae30\ub3c4)\s+\uc131\ub0a8\uc2dc\s+"
    r"(?P<district>\uc218\uc815\uad6c|\uc911\uc6d0\uad6c|\ubd84\ub2f9\uad6c)\s+"
    r"(?P<street>[^\s,()]+(?:\ub85c|\uae38|\ub3d9|\ub9ac|\uac00))\s+"
    r"(?P<number>(?:\uc0b0\s*)?\d+(?:-\d+)?)(?:\ubc88\uc9c0)?(?=$|[\s,(])"
)
CORPORATE = r"(?:\uc8fc\uc2dd\ud68c\uc0ac|\uc720\ud55c\ud68c\uc0ac|\(\s*\uc8fc\s*\)|\(\s*\uc720\s*\)|\u3231)"


def address_key(value: str) -> tuple[str, str, str] | None:
    text = match_text(value)
    if has_masked_address(text):
        return None
    found = ADDRESS.match(text)
    if not found:
        return None
    tail = text[found.end():]
    # Multiple house numbers or ranges are not a single verified building.
    unit_list = r"\s*,\s*(?:\d+(?:-\d+)?\s*[,~ ]\s*)*\d+(?:-\d+)?(?:\uce35|\ud638|\ub3d9)"
    if re.match(r"\s*[,~/]\s*\d", tail) and not re.match(unit_list, tail):
        return None
    if re.search(r"\uc678\s*\d*\s*\ud544\uc9c0", tail):
        return None
    return found["district"], found["street"], found["number"].replace(" ", "")


def search_name(value: str) -> str:
    text = match_text(value)
    text = re.sub(r"^" + CORPORATE + r"\s*", "", text)
    return re.sub(r"\s*" + CORPORATE + r"$", "", text).strip()


def name_key(value: str) -> str:
    return search_name(value).replace(" ", "").casefold()


def eligible(store: dict) -> bool:
    return bool(address_key(store.get("address", "")) and name_key(store.get("name", "")))


def select_place(store: dict, payload: dict) -> tuple[tuple[float, float] | None, str, dict]:
    if not isinstance(payload, dict) or not isinstance(payload.get("documents"), list):
        raise RuntimeError("Invalid Kakao keyword response.")
    meta = payload.get("meta")
    if not isinstance(meta, dict) or not isinstance(meta.get("is_end"), bool):
        raise RuntimeError("Missing Kakao keyword pagination metadata.")
    documents = payload["documents"]
    if any(not isinstance(d, dict) for d in documents):
        raise RuntimeError("Invalid Kakao keyword document.")
    evidence = {"candidates": [{k: d.get(k) for k in
                ("id", "place_name", "road_address_name", "address_name", "x", "y")}
                for d in documents]}
    if not meta["is_end"]:
        return None, "keyword_results_incomplete", evidence
    source = address_key(store.get("address", ""))
    if source is None:
        return None, "keyword_unverifiable_address", evidence
    matches = []
    address_matches = 0
    for document in documents:
        if source not in (address_key(document.get("road_address_name", "")),
                          address_key(document.get("address_name", ""))):
            continue
        address_matches += 1
        if name_key(store.get("name", "")) != name_key(document.get("place_name", "")):
            continue
        point = coordinate_pair({"lat": document.get("y"), "lng": document.get("x")})
        matches.append((point, document))
    if len(matches) != 1:
        reason = ("keyword_ambiguous" if len(matches) > 1 else
                  "keyword_not_found" if not documents else
                  "keyword_name_or_coordinate_mismatch" if address_matches else "keyword_address_mismatch")
        return None, reason, evidence
    point, document = matches[0]
    if not (document.get("id") and point and 37.25 <= point[0] <= 37.55 and 126.95 <= point[1] <= 127.30):
        return None, "keyword_name_or_coordinate_mismatch", evidence
    evidence["acceptedPlaceId"] = document["id"]
    evidence["addressKey"] = list(source)
    return point, "geocoded_keyword_address_match", evidence


def geocode_place(store: dict, key: str) -> tuple[tuple[float, float] | None, str, dict]:
    if not eligible(store):
        return None, "keyword_unverifiable_address", {}
    query = CITY + " " + search_name(store["name"])
    url = "https://dapi.kakao.com/v2/local/search/keyword.json?" + urlencode({"query": query, "size": 15})
    request = Request(url, headers={"Authorization": "KakaoAK " + key})
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except HTTPError as exc:
        # Invalid requests, permissions and quota failures are not empty searches.
        raise RuntimeError(f"Kakao keyword HTTP {exc.code}; stopped without publishing.") from None
    except (OSError, ValueError):
        raise RuntimeError("Kakao keyword request failed; stopped without publishing.") from None
    point, status, evidence = select_place(store, payload)
    evidence["query"] = query
    return point, status, evidence
