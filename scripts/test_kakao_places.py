"""No-network tests for strict place matching and refresh integration."""
import copy
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import kakao_places as places
import update_stores as updater

ROAD = "\uacbd\uae30 \uc131\ub0a8\uc2dc \uc911\uc6d0\uad6c \uc0b0\uc131\ub300\ub85c 286"
NAME = "\uc138\uc885\ud56d\uacf5\uc5ec\ud589\uc0ac"


class KeywordChecks(unittest.TestCase):
    def setUp(self):
        self.store = {"id": "original", "name": "\uc8fc\uc2dd\ud68c\uc0ac " + NAME,
                      "address": ROAD + ", 2\uce35 (\uc911\uc559\ub3d9)",
                      "lat": None, "lng": None, "geocodingStatus": "not_found"}
        self.document = {"id": "123", "place_name": NAME, "road_address_name": ROAD,
                         "address_name": "\uacbd\uae30 \uc131\ub0a8\uc2dc \uc911\uc6d0\uad6c \uc911\uc559\ub3d9 361",
                         "y": "37.4424", "x": "127.1526"}

    def choose(self, *documents, end=True):
        return places.select_place(self.store, {"documents": list(documents), "meta": {"is_end": end}})

    def test_exact_building_and_name_match_keeps_source_unchanged(self):
        before = copy.deepcopy(self.store)
        point, status, evidence = self.choose(self.document)
        self.assertEqual(point, (37.4424, 127.1526))
        self.assertEqual(status, "geocoded_keyword_address_match")
        self.assertEqual(evidence["acceptedPlaceId"], "123")
        self.assertEqual(self.store, before)

    def test_region_abbreviation_and_whitespace_only(self):
        document = dict(self.document, road_address_name=ROAD.replace("\uacbd\uae30 ", "\uacbd\uae30\ub3c4  "))
        self.assertIsNotNone(self.choose(document)[0])

    def test_different_house_district_road_or_city_rejected(self):
        for address in (ROAD.replace("286", "324-4"), ROAD.replace("286", "286-1"),
                        ROAD.replace("\uc911\uc6d0\uad6c", "\uc218\uc815\uad6c"),
                        ROAD.replace("\uc0b0\uc131\ub300\ub85c", "\uc0b0\uc131\ub300\ub85c1\uae38"),
                        ROAD.replace("\uc131\ub0a8\uc2dc", "\ud558\ub0a8\uc2dc")):
            self.assertIsNone(self.choose(dict(self.document, road_address_name=address))[0])

    def test_known_sejong_false_positive_rejected(self):
        document = dict(self.document, place_name="\uc138\uc885\uc5ec\ud589\uc0ac",
                        road_address_name=ROAD.replace("286", "324-4"))
        self.assertEqual(self.choose(document)[1], "keyword_address_mismatch")

    def test_other_name_or_branch_at_same_building_rejected(self):
        for name in ("Other", NAME + "\ubd84\ub2f9\uc810", NAME + "\ubcf8\uc810"):
            self.assertIsNone(self.choose(dict(self.document, place_name=name))[0])

    def test_lot_address_matches_only_same_exact_lot(self):
        self.store["address"] = self.document["address_name"] + "\ubc88\uc9c0, 2\uce35"
        self.assertIsNotNone(self.choose(self.document)[0])
        self.store["address"] = self.store["address"].replace("361", "361-1")
        self.assertIsNone(self.choose(self.document)[0])

    def test_explicit_unit_numbers_do_not_change_building(self):
        for tail in (", 101-3\ud638", ", 101,102,103\ud638", ", 1, 2\uce35"):
            self.assertEqual(places.address_key(ROAD + tail), places.address_key(ROAD))
        self.assertIsNone(places.address_key(ROAD + " \uc6781\ud544\uc9c0"))

    def test_masked_incomplete_and_multiple_numbers_not_eligible(self):
        for address in (ROAD.replace("286", "***"), ROAD.replace("286", ""), ROAD + ", 288",
                        ROAD.replace("286", "286~288"), "", "\uc11c\uc6b8\uc2dc \uc0b0\uc131\ub300\ub85c 286"):
            store = dict(self.store, address=address)
            with patch("kakao_places.urlopen") as request:
                self.assertIsNone(places.geocode_place(store, "dummy")[0])
            request.assert_not_called()

    def test_duplicate_candidates_and_partial_results_rejected(self):
        self.assertEqual(self.choose(self.document, dict(self.document, id="456"))[1], "keyword_ambiguous")
        self.assertEqual(self.choose(self.document, end=False)[1], "keyword_results_incomplete")

    def test_invalid_and_outside_coordinates_rejected(self):
        for y, x in ((True, 127.1), ("nan", 127.1), (37.4, None), (37.56, 126.97)):
            self.assertIsNone(self.choose(dict(self.document, y=y, x=x))[0])

    def test_invalid_response_is_error_not_not_found(self):
        for payload in ({}, {"documents": []}, {"documents": {}, "meta": {"is_end": True}}):
            with self.assertRaises(RuntimeError):
                places.select_place(self.store, payload)

    def test_http_errors_stop_instead_of_being_empty_results(self):
        for status in (400, 401, 403, 429, 500):
            with patch("kakao_places.urlopen", side_effect=HTTPError("url", status, "secret", {}, None)):
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}") as context:
                    places.geocode_place(self.store, "dummy")
                self.assertNotIn("secret", str(context.exception))

    def test_fallback_used_only_after_address_failure_and_budgeted(self):
        import os
        for budget, address_result, expected_calls in ((1, None, 0), (2, None, 1), (2, (37.4, 127.1), 0)):
            with patch.dict(os.environ, {"KAKAO_REST_API_KEY": "dummy"}), \
                    patch.object(updater, "geocode_kakao", return_value=address_result), \
                    patch.object(updater, "geocode_place", return_value=((37.4424, 127.1526), "geocoded_keyword_address_match", {})) as lookup:
                store = dict(self.store)
                updater.enrich_coordinates([store], {}, 0, budget)
                self.assertEqual(lookup.call_count, expected_calls)

    def test_name_match_does_not_cache_other_merchant(self):
        import os
        with patch.dict(os.environ, {"KAKAO_REST_API_KEY": "dummy"}), \
                patch.object(updater, "geocode_kakao", return_value=None), \
                patch.object(updater, "geocode_place", side_effect=[((37.4424, 127.1526), "geocoded_keyword_address_match", {}),
                                                                  (None, "keyword_name_or_coordinate_mismatch", {})]) as lookup:
            stores = [dict(self.store), dict(self.store, id="other", name="Other")]
            cache = {}
            updater.enrich_coordinates(stores, cache, 0, 4)
            self.assertEqual(lookup.call_count, 2)
            self.assertIsNone(stores[1]["lat"])
            self.assertEqual(cache, {})


if __name__ == "__main__":
    unittest.main()
