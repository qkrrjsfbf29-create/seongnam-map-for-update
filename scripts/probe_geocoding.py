#!/usr/bin/env python3
"""Five read-only requests for one public merchant; never modifies merchant data."""
import json
import os
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def main():
    key = os.environ["KAKAO_REST_API_KEY"]
    original = "\uacbd\uae30 \uc131\ub0a8\uc2dc \uc911\uc6d0\uad6c \uc0b0\uc131\ub300\ub85c 286, 2\uce35 (\uc911\uc559\ub3d9)"
    base = "\uacbd\uae30 \uc131\ub0a8\uc2dc \uc911\uc6d0\uad6c \uc0b0\uc131\ub300\ub85c 286"
    queries = [("address", original), ("address", base),
               ("address", base.replace("\uacbd\uae30 ", "\uacbd\uae30\ub3c4 ", 1)),
               ("keyword", original), ("keyword", "\uc131\ub0a8 \uc138\uc885\ud56d\uacf5\uc5ec\ud589\uc0ac")]
    results = []
    for kind, query in queries:
        request = Request("https://dapi.kakao.com/v2/local/search/" + kind + ".json?" + urlencode({"query": query}),
                          headers={"Authorization": "KakaoAK " + key})
        try:
            with urlopen(request, timeout=30) as response:
                payload = json.load(response)
                status = response.status
        except HTTPError as error:
            results.append({"endpoint": kind, "query": query, "httpStatus": error.code})
            if error.code in (401, 403, 429) or error.code >= 500:
                break
            continue
        results.append({"endpoint": kind, "query": query, "httpStatus": status,
                        "meta": payload.get("meta"), "documents": payload.get("documents", [])[:3]})
    serialized = json.dumps(results, ensure_ascii=False, indent=2)
    print(serialized)
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as output:
            output.write("## One-address diagnostic (no data changed)\n\n```json\n" + serialized + "\n```\n")


if __name__ == "__main__":
    main()
