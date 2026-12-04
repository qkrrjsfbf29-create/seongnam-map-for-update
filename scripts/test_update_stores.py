"""Offline regression tests; no API keys or network requests are used."""
import argparse
import copy
import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from test_kakao_places import KeywordChecks

spec = importlib.util.spec_from_file_location("updater", Path(__file__).with_name("update_stores.py"))
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)


class SourceChecks(unittest.TestCase):
    def setUp(self):
        self.row = {updater.COL_SEQUENCE: "1", updater.COL_NAME: "Test Mart",
                    updater.COL_CATEGORY: "market", updater.COL_POSTAL_CODE: "13437",
                    updater.COL_ADDRESS: "Test address", updater.COL_REFERENCE_DATE: "2025-11-23"}
        self.store = updater.normalize_row(self.row)
        self.store.update(lat=37.42, lng=127.12, geocodingStatus="geocoded")
        self.previous = {"metadata": {"datasetDate": "20251123"}, "stores": [self.store]}

    def status(self, previous, date, stores):
        with patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO()):
            return updater.report_source_check(previous, date, "/test", stores)

    def test_order_and_geocoding_status_do_not_change_source(self):
        second = dict(self.store, id="second", name="Second")
        changed = dict(self.store, geocodingStatus="cached")
        self.assertEqual(updater.row_signature([self.store, second], updater.SOURCE_FIELDS),
                         updater.row_signature([second, changed], updater.SOURCE_FIELDS))

    def test_same_date_content_change_is_detected(self):
        self.assertEqual(self.status(self.previous, "20251123", [dict(self.store, name="Changed")]),
                         "same_date_source_changed")

    def test_new_date_and_first_snapshot(self):
        self.assertEqual(self.status(self.previous, "20251124", [self.store]), "new_reference_date")
        self.assertEqual(self.status(None, "20251123", [self.store]), "first_snapshot")

    def test_legacy_date_does_not_look_like_a_new_release(self):
        previous = copy.deepcopy(self.previous)
        previous["metadata"]["datasetDate"] = "2025-11-23"
        self.assertEqual(self.status(previous, "20251123", [self.store]), "source_unchanged")
        with self.assertRaises(RuntimeError):
            self.status(previous, "20251122", [self.store])

    def test_invalid_and_future_dates_fail(self):
        for value in ("20250230", "2025112", "not-a-date"):
            with self.assertRaises(ValueError):
                updater.parse_reference_date(value)
        with self.assertRaises(RuntimeError):
            self.status(self.previous, "20990101", [self.store])

    def test_incomplete_or_changing_pagination_fails(self):
        oas = {"paths": {"/test": {"get": {"summary": "test_20251123"}}}}
        for pages in ([{"totalCount": 2, "data": [self.row]}, {"totalCount": 2, "data": []}],
                      [{"data": [self.row]}],
                      [{"totalCount": 2, "data": [self.row]}, {"totalCount": 3, "data": [self.row]}]):
            with patch.object(updater, "request_json", side_effect=[oas] + pages):
                with self.assertRaises(RuntimeError):
                    updater.fetch_public_data("dummy", per_page=1)

    def run_refresh(self, coordinate_improved=False):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            old_store = dict(self.store)
            if coordinate_improved:
                old_store.update(lat=None, lng=None)
            updater.write_outputs(output, "20251123", "/test", [old_store])
            paths = [output / "stores.json", output / "stores.csv"]
            before = [p.read_bytes() for p in paths]
            args = argparse.Namespace(output_dir=output, legacy_csv=output / "absent.csv",
                                      geocode_delay=0, max_geocode=0)

            def enrich(stores, *unused):
                stores[0].update(lat=37.42, lng=127.12, geocodingStatus="cached")
                return 0

            with patch.dict(os.environ, {"DATA_GO_KR_API_KEY": "dummy",
                                         "GITHUB_STEP_SUMMARY": str(output / "summary.md")}, clear=True), \
                    patch.object(updater, "parse_args", return_value=args), \
                    patch.object(updater, "fetch_public_data", return_value=("20251123", "/test", [self.row])), \
                    patch.object(updater, "enrich_coordinates", side_effect=enrich), \
                    patch.object(updater, "MIN_PUBLISH_COORDINATES", 0), redirect_stdout(io.StringIO()):
                self.assertEqual(updater.main(), 0)
            after = [p.read_bytes() for p in paths]
            summary = (output / "summary.md").read_text()
            self.assertIn("source_unchanged", summary)
            if coordinate_improved:
                self.assertNotEqual(before, after)
                self.assertIn("Publication: rebuilt", summary)
            else:
                self.assertEqual(before, after)
                self.assertIn("generatedAt preserved", summary)

    def test_noop_preserves_json_csv_and_generated_at(self):
        self.run_refresh()

    def test_coordinate_improvement_still_publishes(self):
        self.run_refresh(coordinate_improved=True)

    def test_failed_geocodes_count_toward_request_limit(self):
        stores = [dict(self.store, address=str(i), lat=None, lng=None) for i in range(4)]
        with patch.dict(os.environ, {"KAKAO_REST_API_KEY": "dummy"}, clear=True), \
                patch.object(updater, "geocode_kakao", return_value=None) as lookup:
            self.assertEqual(updater.enrich_coordinates(stores, {}, 0, 2), 0)
        self.assertEqual(lookup.call_count, 2)
        self.assertEqual(stores[-1]["geocodingStatus"], "needs_geocoding")

    def test_zero_request_budget_still_reuses_cached_coordinates(self):
        stores = [dict(self.store, lat=None, lng=None)]
        with patch.dict(os.environ, {"KAKAO_REST_API_KEY": "dummy"}, clear=True), \
                patch.object(updater, "geocode_kakao") as lookup:
            updater.enrich_coordinates(stores, {self.store["address"]: (37.42, 127.12)}, 0, 0)
        lookup.assert_not_called()
        self.assertEqual(stores[0]["lat"], 37.42)



class IntegrityChecks(unittest.TestCase):
    def setUp(self):
        self.old = {"id": "old", "name": "Test Mart", "address": "Road 10,  201 (Town)",
                    "category": "market", "postalCode": "13437", "referenceDate": "2025-11-23",
                    "lat": 37.42, "lng": 127.12, "geocodingStatus": "cached"}
        self.new = dict(self.old, id="new", address="Road 10, 201 (Town)", lat=None, lng=None)

    def test_whitespace_only_match_preserves_units(self):
        from store_integrity import coordinate_cache, match_text
        cache = coordinate_cache([self.old])
        self.assertIn(match_text(self.new["address"]), cache)
        self.assertNotIn(match_text("Road 10, 202 (Town)"), cache)
        self.assertNotIn(match_text("Road 10"), cache)
        self.assertEqual(match_text(" A\t B\n C "), "A B C")

    def test_conflicting_and_invalid_coordinates_are_not_reused(self):
        from store_integrity import coordinate_cache
        conflict = dict(self.new, lat=37.5, lng=127.12)
        self.assertEqual(coordinate_cache([self.old, conflict]), {})
        for lat, lng in [(float("nan"), 127), (37, float("inf")), (91, 127), (True, 127), (37, None)]:
            self.assertEqual(coordinate_cache([dict(self.old, lat=lat, lng=lng)]), {})

    def test_json_and_csv_cache_conflict_is_not_order_dependent(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / "old.json").write_text(json.dumps({"stores": [self.old]}))
            (path / "new.csv").write_text("address,lat,lng\n\"Road 10, 201 (Town)\",37.5,127.12\n")
            for paths in ([path / "old.json", path / "new.csv"], [path / "new.csv", path / "old.json"]):
                self.assertEqual(updater.load_coordinate_cache(paths), {})

    def test_id_survives_sequence_category_and_date_changes(self):
        from store_integrity import preserve_store_ids
        store = dict(self.new, category="new category", referenceDate="2026-11-19")
        result = preserve_store_ids([store], [self.old])
        self.assertEqual(store["id"], "old")
        self.assertEqual(result["migrations"], [{"from": "new", "to": "old"}])
        self.assertEqual(preserve_store_ids([store], [self.old])["migrations"], [])

    def test_identity_requires_unique_name_and_full_address(self):
        from store_integrity import preserve_store_ids
        for store in (dict(self.new, name="Other"), dict(self.new, address="Road 10, 202 (Town)")):
            preserve_store_ids([store], [self.old])
            self.assertEqual(store["id"], "new")
        store = dict(self.new)
        result = preserve_store_ids([store], [self.old, dict(self.old, id="other")])
        self.assertEqual(store["id"], "new")
        self.assertEqual(result["ambiguous"], 1)
        current = [dict(self.new), dict(self.new, id="another")]
        preserve_store_ids(current, [self.old])
        self.assertEqual([s["id"] for s in current], ["new", "another"])

    def test_favorite_aliases_preserve_history_and_reject_unsafe_links(self):
        from store_integrity import merge_favorite_aliases
        stores = [dict(self.old), dict(self.old, id="other")]
        aliases = merge_favorite_aliases(stores,
            [{"legacy": "intermediate", "old": "other", "missing": "removed",
              "cycleA": "cycleB", "cycleB": "cycleA"}],
            [{"from": "intermediate", "to": "old"}, {"from": "new", "to": "old"}])
        self.assertEqual(aliases, {"intermediate": "old", "legacy": "old", "new": "old"})
        self.assertEqual(merge_favorite_aliases(stores, [aliases], []), aliases)
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            merge_favorite_aliases(stores, [{"legacy": "old"}], [{"from": "legacy", "to": "other"}])

    def test_quality_guard_detects_coordinate_count_and_id_regressions(self):
        from store_integrity import publication_errors
        previous = [dict(self.old, id=str(i)) for i in range(100)]
        current = [dict(s) for s in previous]
        for s in current[:6]:
            s.update(lat=None, lng=None)
        self.assertTrue(any("Coordinate coverage" in e for e in publication_errors(current, previous, 0)))
        self.assertTrue(any("Merchant count" in e for e in publication_errors(current[:80], previous, 0)))
        self.assertTrue(any("Duplicate" in e for e in publication_errors([self.old, self.old], [], 0)))
        self.assertTrue(any("different name/address" in e for e in publication_errors([dict(self.old, name="Other")], [self.old], 0)))
        self.assertFalse(publication_errors(previous, previous, 0))

    def test_failed_quality_check_does_not_overwrite_published_files(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            updater.write_outputs(output, "20251123", "/test", [self.old])
            files = [output / "stores.json", output / "stores.csv"]
            before = [p.read_bytes() for p in files]
            row = {updater.COL_SEQUENCE: "2", updater.COL_NAME: "Other",
                   updater.COL_ADDRESS: "Different road", updater.COL_REFERENCE_DATE: "2026-11-19"}
            args = argparse.Namespace(output_dir=output, legacy_csv=output / "absent.csv",
                                      geocode_delay=0, max_geocode=0, recovery_baseline=None)
            with patch.dict(os.environ, {"DATA_GO_KR_API_KEY": "dummy"}, clear=True), \
                    patch.object(updater, "parse_args", return_value=args), \
                    patch.object(updater, "fetch_public_data", return_value=("20261119", "/new", [row])), \
                    patch.object(updater, "MIN_PUBLISH_COORDINATES", 1), redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, "Publication blocked"):
                    updater.main()
            self.assertEqual(before, [p.read_bytes() for p in files])

    def test_new_snapshot_id_reuse_is_a_noop_on_the_next_refresh(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            row = {updater.COL_SEQUENCE: "999", updater.COL_NAME: self.old["name"],
                   updater.COL_CATEGORY: self.old["category"], updater.COL_ADDRESS: self.new["address"],
                   updater.COL_POSTAL_CODE: self.old["postalCode"], updater.COL_REFERENCE_DATE: "2026-11-19"}
            saved = dict(self.old, address=self.new["address"], referenceDate="2026-11-19")
            updater.write_outputs(output, "20261119", "/new", [saved],
                                  favorite_aliases={updater.normalize_row(row)["id"]: "old", "previous-raw-id": "old"})
            files = [output / "stores.json", output / "stores.csv"]
            before = [p.read_bytes() for p in files]
            args = argparse.Namespace(output_dir=output, legacy_csv=output / "absent.csv",
                                      geocode_delay=0, max_geocode=0, recovery_baseline=None)
            with patch.dict(os.environ, {"DATA_GO_KR_API_KEY": "dummy"}, clear=True), \
                    patch.object(updater, "parse_args", return_value=args), \
                    patch.object(updater, "fetch_public_data", return_value=("20261119", "/new", [row])), \
                    patch.object(updater, "MIN_PUBLISH_COORDINATES", 0), redirect_stdout(io.StringIO()):
                self.assertEqual(updater.main(), 0)
            self.assertEqual(before, [p.read_bytes() for p in files])

class GeocodingRecoveryChecks(unittest.TestCase):
    def test_masked_addresses_are_not_geocoded_in_staging(self):
        from geocode_recovery import geocode_address, geocode_missing
        store = {"address": "Road ***", "category": "market", "lat": 37.42, "lng": 127.12}
        with patch("geocode_recovery.urlopen") as request, patch("geocode_recovery.geocode_address") as lookup:
            self.assertEqual(geocode_address(store["address"], "dummy"), (None, "redacted_address"))
            result = geocode_missing([store], "dummy", 10, 1, lambda _: None, lookup)
        request.assert_not_called()
        lookup.assert_not_called()
        self.assertEqual(result["requestsCompleted"], 0)
        self.assertIsNone(store["lat"])

    def test_final_validation_keeps_source_and_validates_favorite_mapping(self):
        from finalize_recovery import prepare_publication
        from store_integrity import publication_errors
        rows = [
            {"id": "new", "name": "Mart", "category": "market", "address": "Road 1",
             "postalCode": "", "referenceDate": "2026-11-19", "lat": 37.42, "lng": 127.12},
            {"id": "masked", "name": "Masked", "category": "market", "address": "Road ***",
             "postalCode": "", "referenceDate": "2026-11-19", "lat": 37.42, "lng": 127.12},
        ]
        source = {"metadata": {"datasetDate": "20261119", "endpointPath": "/new"}, "stores": rows}
        baseline = {"stores": [dict(rows[0], id="old")]}
        candidate = copy.deepcopy(source)
        candidate["stores"][0]["id"] = "old"
        original = copy.deepcopy(candidate)
        report = {"idMigrations": [{"from": "new", "to": "old"}], "coordinatesAfter": 2}
        with patch("finalize_recovery.publication_errors",
                   side_effect=lambda stores, previous: publication_errors(stores, previous, 0)):
            clean, summary = prepare_publication(candidate, report, source, baseline)
        self.assertEqual(candidate, original)
        self.assertEqual(len(clean["stores"]), 2)
        self.assertEqual(summary["coordinatesAfter"], 1)
        self.assertEqual(summary["maskedCoordinatesCleared"], 1)
        self.assertEqual(summary["missingCoordinateReasons"], {"redacted_address": 1})
        self.assertEqual(clean["metadata"]["favoriteIdAliases"], {"new": "old"})
        self.assertIsNone(clean["stores"][1]["lat"])
        self.assertEqual(clean["stores"][0]["id"], "old")
        bad = copy.deepcopy(candidate)
        bad["stores"][0]["name"] = "Changed"
        with self.assertRaisesRegex(ValueError, "source fields"):
            prepare_publication(bad, report, source, baseline)
        with self.assertRaisesRegex(ValueError, "migration mapping"):
            prepare_publication(candidate, dict(report, idMigrations=[]), source, baseline)

    def test_rehearsal_excludes_masked_taxi_even_with_existing_coordinates(self):
        from audit_recovery import rehearse
        taxi = TaxiFilterChecks()
        taxi.setUp()
        valid = dict(taxi.taxi, id="valid", name="Office", address=taxi.valid_address)
        current = {"metadata": {"datasetDate": "20261119"}, "stores": [taxi.taxi, valid]}
        original = copy.deepcopy(current)
        baseline = {"metadata": {"datasetDate": "20251123"}, "stores": []}
        candidate, report = rehearse(current, baseline)
        self.assertEqual(current, original)
        self.assertEqual(candidate["stores"], [valid])
        self.assertEqual(candidate["metadata"]["totalCount"], 1)
        self.assertEqual(candidate["metadata"]["sourceRowCount"], 2)
        self.assertEqual(report["excludedTaxiRows"], 1)
        self.assertEqual(report["excludedTaxiCoordinates"], 1)
        self.assertEqual(report["excludedStoreIds"], ["taxi"])

    def test_deduplicates_whitespace_and_reuses_valid_coordinates(self):
        from geocode_recovery import geocode_missing
        stores = [{"address": "Road  1", "lat": None, "lng": None},
                  {"address": "Road 1", "lat": None, "lng": None},
                  {"address": "Road 2", "lat": 37.42, "lng": 127.12}]
        with patch("geocode_recovery.time.sleep"), patch("geocode_recovery.geocode_address") as unused:
            calls = []
            def lookup(address, key):
                calls.append(address)
                return (37.42, 127.12), "geocoded"
            stats = geocode_missing(stores, "dummy", 10, 2, lambda _: None, lookup)
        self.assertEqual(calls, ["Road 1"])
        self.assertEqual(stats["rowsGeocoded"], 2)
        self.assertFalse(stats["budgetExhausted"])

    def test_request_budget_and_api_failure_stop_more_requests(self):
        from geocode_recovery import geocode_missing
        stores = [{"address": f"Road {i}", "lat": None, "lng": None} for i in range(10)]
        with patch("geocode_recovery.time.sleep"):
            stats = geocode_missing(stores, "dummy", 2, 1, lambda _: None,
                                    lambda *_: (None, "not_found"))
        self.assertEqual(stats["requestsCompleted"], 2)
        self.assertTrue(stats["budgetExhausted"])
        def fail(*_):
            raise RuntimeError("Kakao HTTP 429; stopped without publishing.")
        with patch("geocode_recovery.time.sleep"):
            stats = geocode_missing(stores, "dummy", 10, 1, lambda _: None, fail)
        self.assertEqual(stats["requestsCompleted"], 1)
        self.assertIn("429", stats["fatalError"])

    def test_geocoding_rejects_other_cities_and_invalid_responses(self):
        from geocode_recovery import geocode_address
        document = {"x": "127.12", "y": "37.42", "address": {"region_2depth_name": "\uc131\ub0a8\uc2dc \ubd84\ub2f9\uad6c"}}
        with patch("geocode_recovery.urlopen", return_value=io.StringIO(json.dumps({"documents": [document]}))):
            self.assertEqual(geocode_address("Road", "dummy"), ((37.42, 127.12), "geocoded"))
        document["address"]["region_2depth_name"] = "Other city"
        with patch("geocode_recovery.urlopen", return_value=io.StringIO(json.dumps({"documents": [document]}))):
            self.assertEqual(geocode_address("Road", "dummy"), (None, "outside_seongnam"))
        with patch("geocode_recovery.urlopen", return_value=io.StringIO("{}")):
            with self.assertRaises(RuntimeError):
                geocode_address("Road", "dummy")


class TaxiFilterChecks(unittest.TestCase):
    def setUp(self):
        self.taxi = {"id": "taxi", "name": "Taxi", "category": "\ud0dd\uc2dc",
                     "address": "\uacbd\uae30\ub3c4 \uc131\ub0a8\uc2dc \uc911\uc6d0\uad6c \uad11\uba85\ub85c ***",
                     "postalCode": "13437", "referenceDate": "2026-11-19",
                     "lat": 37.42, "lng": 127.12}
        self.valid_address = "\uacbd\uae30 \uc131\ub0a8\uc2dc \ubd84\ub2f9\uad6c \uc0c8\ub098\ub9ac\ub85c 15 (\uc57c\ud0d1\ub3d9)"

    def test_only_taxis_with_unusable_addresses_are_excluded(self):
        from store_integrity import filter_map_stores, is_unlocatable_taxi
        for address in ("", None, "-", self.taxi["address"],
                        "\uacbd\uae30 \uc131\ub0a8\uc2dc \uc911\uc6d0\uad6c",
                        "\uacbd\uae30 \uc6a9\uc778\uc2dc \ub3d9\ubc317\ub85c"):
            self.assertTrue(is_unlocatable_taxi(dict(self.taxi, address=address)))
        valid = dict(self.taxi, address=self.valid_address)
        other = dict(self.taxi, category="restaurant", name="Taxi Restaurant")
        self.assertEqual(filter_map_stores([self.taxi, valid, other]), ([valid, other], [self.taxi]))
        for address in (self.valid_address, "\uacbd\uae30 \uc131\ub0a8\uc2dc \uc57c\ud0d1\ub3d9 123-4",
                        "\uacbd\uae30 \uc131\ub0a8\uc2dc \uc0c8\ub098\ub9ac\ub85c15"):
            self.assertFalse(is_unlocatable_taxi(dict(self.taxi, address=address)))

    def test_other_masked_merchants_remain_without_coordinates(self):
        from store_integrity import clear_masked_coordinates, coordinate_cache, filter_map_stores, publication_errors
        store = dict(self.taxi, category="market")
        self.assertEqual(filter_map_stores([store]), ([store], []))
        self.assertEqual(coordinate_cache([store]), {})
        self.assertIn("Masked addresses must not have map coordinates.", publication_errors([store], [], 0))
        self.assertEqual(clear_masked_coordinates([store]), 1)
        self.assertIsNone(store["lat"])
        self.assertIsNone(store["lng"])
        self.assertEqual(store["geocodingStatus"], "redacted_address")
        self.assertEqual(clear_masked_coordinates([store]), 0)

    def test_masked_address_is_not_sent_to_regular_geocoder(self):
        store = dict(self.taxi, category="market")
        with patch.dict(os.environ, {"KAKAO_REST_API_KEY": "dummy"}, clear=True), \
                patch.object(updater, "geocode_kakao") as lookup:
            updater.enrich_coordinates([store], {store["address"]: (37.42, 127.12)}, 0, 10)
        lookup.assert_not_called()
        self.assertIsNone(store["lat"])
        self.assertEqual(store["geocodingStatus"], "redacted_address")

    def test_masked_taxi_coordinates_are_not_reused(self):
        from store_integrity import coordinate_cache
        self.assertEqual(coordinate_cache([self.taxi]), {})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.json"
            path.write_text(json.dumps({"stores": [self.taxi]}))
            self.assertEqual(updater.load_coordinate_cache([path]), {})

    def test_refresh_filters_before_geocoding_and_remains_a_noop(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            rows = [
                {updater.COL_SEQUENCE: "1", updater.COL_NAME: "Mart", updater.COL_CATEGORY: "market",
                 updater.COL_ADDRESS: self.valid_address, updater.COL_REFERENCE_DATE: "2026-11-19"},
                {updater.COL_SEQUENCE: "2", updater.COL_NAME: "Taxi", updater.COL_CATEGORY: self.taxi["category"],
                 updater.COL_ADDRESS: self.taxi["address"], updater.COL_REFERENCE_DATE: "2026-11-19"},
            ]
            saved = [updater.normalize_row(row) for row in rows]
            for store in saved:
                store.update(lat=37.42, lng=127.12, geocodingStatus="cached")
            updater.write_outputs(output, "20261119", "/new", saved)
            args = argparse.Namespace(output_dir=output, legacy_csv=output / "absent.csv",
                                      geocode_delay=0, max_geocode=0, recovery_baseline=None)
            with patch.dict(os.environ, {"DATA_GO_KR_API_KEY": "dummy", "KAKAO_REST_API_KEY": "dummy"}, clear=True), \
                    patch.object(updater, "parse_args", return_value=args), \
                    patch.object(updater, "fetch_public_data", return_value=("20261119", "/new", rows)), \
                    patch.object(updater, "MIN_PUBLISH_COORDINATES", 0), \
                    patch.object(updater, "geocode_kakao") as lookup, redirect_stdout(io.StringIO()):
                self.assertEqual(updater.main(), 0)
                first = (output / "stores.json").read_bytes()
                first_csv = (output / "stores.csv").read_bytes()
                self.assertEqual(updater.main(), 0)
                self.assertEqual(first, (output / "stores.json").read_bytes())
                self.assertEqual(first_csv, (output / "stores.csv").read_bytes())
                lookup.assert_not_called()
                payload = json.loads(first)
                self.assertEqual(payload["metadata"]["totalCount"], 1)
                self.assertEqual(payload["metadata"]["sourceRowCount"], 2)
                self.assertEqual(payload["metadata"]["excludedRowCount"], 1)
                self.assertEqual(payload["metadata"]["categories"], ["market"])
                self.assertEqual(payload["stores"][0]["name"], "Mart")
                changed_source = [updater.normalize_row(row) for row in rows]
                changed_source[1]["name"] = "Changed excluded taxi"
                self.assertEqual(updater.report_source_check(payload, "20261119", "/new", changed_source),
                                 "same_date_source_changed")

class KeywordRecoveryChecks(unittest.TestCase):
    def test_keyword_evidence_must_reproduce_every_new_coordinate(self):
        from recover_places import verify_keyword_audit
        from test_kakao_places import ROAD, NAME
        row = {"id": "a", "name": NAME, "address": ROAD, "lat": 37.44, "lng": 127.15,
               "geocodingStatus": "geocoded_keyword_address_match"}
        evidence = {"storeIds": ["a"], "sourceName": NAME, "sourceAddress": ROAD, "acceptedPlaceId": "1",
                    "status": row["geocodingStatus"], "candidates": [{"id": "1", "place_name": NAME,
                    "road_address_name": ROAD, "y": "37.44", "x": "127.15"}]}
        verify_keyword_audit([row], [evidence])
        for audit in ([], [evidence, evidence], [dict(evidence, sourceAddress=ROAD + "0")]):
            with self.assertRaises(ValueError):
                verify_keyword_audit([row], audit)
        with self.assertRaises(ValueError):
            verify_keyword_audit([dict(row, lat=37.45)], [evidence])

    def test_resume_clears_ambiguous_multi_lot_match_with_audit(self):
        from recover_places import revalidate_prior_matches
        from test_kakao_places import ROAD, NAME
        address = ROAD + " \uc6781\ud544\uc9c0"
        row = {"id": "a", "name": NAME, "address": address, "lat": 37.44, "lng": 127.15,
               "geocodingStatus": "geocoded_keyword_address_match"}
        evidence = {"storeIds": ["a"], "sourceName": NAME, "sourceAddress": address, "acceptedPlaceId": "1",
                    "status": row["geocodingStatus"], "candidates": [{"id": "1", "place_name": NAME,
                    "road_address_name": ROAD, "y": "37.44", "x": "127.15"}]}
        discarded = revalidate_prior_matches([row], [evidence])
        self.assertEqual(len(discarded), 1)
        self.assertIsNone(row["lat"])
        self.assertEqual(row["id"], "a")
        self.assertEqual(row["address"], address)

    def test_recovery_touches_only_missing_verified_rows(self):
        from recover_places import recover_missing_places
        from test_kakao_places import ROAD, NAME
        row = {"id": "a", "name": NAME, "address": ROAD, "lat": None, "lng": None, "geocodingStatus": "not_found"}
        rows = [row, dict(row, id="b"), dict(row, id="existing", lat=37.4, lng=127.1),
                dict(row, id="masked", address=ROAD.replace("286", "***")),
                dict(row, id="outside", geocodingStatus="outside_seongnam")]
        before = copy.deepcopy(rows)
        with patch("recover_places.time.sleep"), patch("recover_places.geocode_place") as unused:
            lookup = lambda store, key: ((37.44, 127.15), "geocoded_keyword_address_match", {"acceptedPlaceId": "1"})
            result = recover_missing_places(rows, "dummy", 10, 1, lambda *args: None, lookup)
        self.assertEqual(result["requestsCompleted"], 1)
        self.assertEqual(result["rowsRecovered"], 2)
        self.assertFalse(result["budgetExhausted"])
        self.assertEqual(rows[2], before[2])
        self.assertIsNone(rows[3]["lat"])
        self.assertEqual(rows[4], before[4])
        for original, current in zip(before, rows):
            for field in ("id", "name", "address"):
                self.assertEqual(original[field], current[field])

    def test_recovery_budget_and_fatal_errors_prevent_completion(self):
        from recover_places import recover_missing_places
        from test_kakao_places import ROAD, NAME
        for fatal in (False, True):
            rows = [{"id": str(i), "name": NAME + str(i), "address": ROAD,
                     "lat": None, "lng": None, "geocodingStatus": "not_found"} for i in range(3)]
            with patch("recover_places.time.sleep"), patch("recover_places.geocode_place") as lookup:
                if fatal:
                    lookup.side_effect = RuntimeError("No credentials in output")
                else:
                    lookup.return_value = (None, "keyword_not_found", {})
                result = recover_missing_places(rows, "dummy", 1, 1, lambda *args: None, lookup)
            self.assertEqual(lookup.call_count, 1)
            self.assertTrue(result["budgetExhausted"])
            self.assertEqual(bool(result["fatalError"]), fatal)

if __name__ == "__main__":
    unittest.main()
