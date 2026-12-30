"""ZIP code, neighborhood and borough searches (place_search.py), owner,
Dec 30 2026 meeting. Fixture rows are real, captured 2026-12-30."""

import html
import json
import os
import unittest
from unittest import mock

import area_service
import building_service
import place_search
from place_search import find_neighborhoods, read_place
from tests.app_test_support import reset_rate_limits
from tests.test_area_lookup import FakeOfficialsClient, _client, fake_get_json

with open(os.path.join(os.path.dirname(__file__), "fixtures", "area", "places.json"), encoding="utf-8") as _h:
    PLACES = json.load(_h)


class _Case(unittest.TestCase):
    def setUp(self):
        reset_rate_limits()
        for module in (area_service, place_search):
            module.clear_caches()
            self.addCleanup(module.clear_caches)

    def city(self, fail=()):
        street_get, _ = fake_get_json(fail)
        self.calls = calls = []

        def get(url, params=None):
            calls.append((url, params or {}))
            for kind in fail:
                if kind in url:
                    raise building_service.LookupUnavailable("down")
            if url == place_search.NEIGHBORHOODS_URL:
                return PLACES["nta"]
            if url == area_service.PLUTO_URL and "$group" in params:
                return [] if "10099" in params["$where"] else PLACES["zip_10457"]
            return street_get(url, params)

        patcher = mock.patch.object(area_service, "_get_json", get)
        patcher.start()
        self.addCleanup(patcher.stop)

    def get(self, query, **kwargs):
        self.city(**kwargs)
        response = _client().get("/area?" + query)
        return response.status_code, html.unescape(response.get_data(as_text=True))


class ReadPlaceTests(unittest.TestCase):
    def test_only_a_bare_zip_or_borough_counts(self):
        for text, expected in {
            "10457": ("zip", "10457"), " bronx, ny 10457 ": ("zip", "10457"), "90210": ("zip", "90210"),
            "Bronx": ("borough", "Bronx"), "the bronx": ("borough", "Bronx"), "Staten Island, NY": ("borough", "Staten Island"),
            "Queens Blvd": None, "Echo Place 10457": None, "Brooklyn Heights": None, "New York": None, "149": None, "": None,
        }.items():
            with self.subTest(text=text):
                self.assertEqual(read_place(text), expected)


class FindNeighborhoodTests(_Case):
    def names(self, text, borough=None):
        return [(n.name, n.borough) for n in find_neighborhoods(text, borough)]

    def test_names_are_matched_in_full(self):
        self.city()
        self.assertEqual(self.names("fordham"), [("Fordham", "Bronx")])
        self.assertEqual(self.names("Fordham, Bronx, NY 10458"), [("Fordham", "Bronx")])
        self.assertEqual(self.names("East New York Brooklyn"), [("East New York", "Brooklyn")])
        self.assertEqual(self.names("bed-stuy"), [("Bedford-Stuyvesant", "Brooklyn")])
        self.assertEqual(self.names("Westchester Sq"), [("Westchester Square", "Bronx")])
        for text in ("Bedford", "Ford", "asdf", "East", ""):
            with self.subTest(text=text):
                self.assertEqual(self.names(text), [])

    def test_a_road_with_a_neighborhoods_name_is_still_a_street(self):
        self.city()
        for text in ("Pelham Parkway", "Fordham Rd", "Echo Place"):
            with self.subTest(text=text):
                self.assertEqual(self.names(text), [])

    def test_the_same_name_in_two_boroughs(self):
        self.city()
        self.assertEqual(self.names("Murray Hill"), [("Murray Hill", "Manhattan"), ("Murray Hill", "Queens")])
        self.assertEqual(self.names("Murray Hill", "Queens"), [("Murray Hill", "Queens")])
        self.assertEqual(self.names("Fordham", "Queens"), [])

    def test_a_grouped_neighborhood_says_what_it_covers(self):
        self.city()
        self.assertEqual(find_neighborhoods("Red Hook")[0].covers, "Carroll Gardens, Cobble Hill, Gowanus, Red Hook")
        self.assertIsNone(find_neighborhoods("Bedford-Stuyvesant")[0].covers)

    def test_trouble_with_the_list_falls_back_to_a_street_search(self):
        self.city(fail=("hm78-6dwm",))
        self.assertEqual(self.names("Fordham"), [])


class PlaceLookupTests(_Case):
    def test_a_zip_code_adds_up_its_lots(self):
        self.city()
        report = place_search.lookup_zip("10457", client=FakeOfficialsClient())
        self.assertEqual(report.label, "ZIP code 10457, Bronx")
        self.assertEqual(report.lot_count, sum(int(r["n"]) for r in PLACES["zip_10457"]))
        self.assertEqual(report.homes, sum(int(r["unitsres"]) for r in PLACES["zip_10457"]))
        self.assertEqual(report.council[0], 15)
        self.assertEqual(report.assembly, [86])
        self.assertEqual({o.office for o in report.officials}, {"council", "assembly", "state_senate", "congress"})
        self.assertEqual(report.buildings, [])

    def test_many_blocks_are_asked_about_in_batches(self):
        self.city()
        rows = [{"borough": "BX", "block": str(i), "latitude": 40.8 + i / 10000, "longitude": -73.9} for i in range(900)]
        place_search._districts(rows)
        for url, _ in area_service.DISTRICT_LAYERS.values():
            asked = [p["geometry"].count("[-73") for u, p in self.calls if u == url]
            self.assertEqual(asked, [40] * place_search.MAX_BATCHES)

    def test_a_map_that_fails_for_part_of_the_area_is_left_out(self):
        rows = [{"borough": "BX", "block": str(i), "latitude": 40.8 + i / 10000, "longitude": -73.9} for i in range(80)]
        answers = [{"assembly": [77], "state_senate": [32], "congress": [15]}, {"assembly": [], "state_senate": [33], "congress": [15]}]
        with mock.patch.object(area_service, "districts_at", side_effect=answers):
            self.assertEqual(place_search._districts(rows), {"assembly": [], "state_senate": [32, 33], "congress": [15]})


class PlacePageTests(_Case):
    def test_a_zip_code_in_either_box(self):
        for query in ("street=10457&borough=", "street=&zip=10457", "street=Bronx&zip=10457", "street=Bronx+NY+10457"):
            with self.subTest(query=query):
                status, body = self.get(query)
                self.assertEqual(status, 200)
                self.assertIn("ZIP code 10457, Bronx", body)
                self.assertIn("Representatives in this area", body)
                self.assertIn("Bronx Community Board 5", body)
                self.assertIn("Search your street above to see its buildings", body)
                self.assertNotIn("This street crosses", body)

    def test_a_neighborhood(self):
        status, body = self.get("street=Red+Hook")
        self.assertEqual(status, 200)
        self.assertIn("Red Hook, Brooklyn", body)
        self.assertIn("Shows Carroll Gardens, Cobble Hill, Gowanus, Red Hook.", body)
        self.assertIn("/area?street=Red+Hook&borough=Brooklyn&as=street", body)
        where = next(p["$where"] for u, p in self.calls if u == area_service.PLUTO_URL)
        self.assertRegex(where, r"^bct2020 in \('3\d{6}'")

    def test_a_neighborhood_in_two_boroughs_asks_which(self):
        status, body = self.get("street=Murray+Hill")
        self.assertEqual(status, 200)
        self.assertIn("Which borough?", body)
        self.assertIn("Murray Hill, Queens", body)

    def test_a_zip_outside_the_neighborhood_shows_all_of_it_with_a_note(self):
        status, body = self.get("street=Red+Hook&zip=10001")
        self.assertEqual(status, 200)
        self.assertIn("ZIP code 10001 isn't in Red Hook", body)

    def test_a_neighborhood_under_the_wrong_borough_offers_the_right_one(self):
        status, body = self.get("street=Red+Hook&borough=Queens")
        self.assertEqual(status, 404)
        self.assertIn(">Red Hook, Brooklyn</a>", body)
        self.assertIn("A different borough", body)

    def test_as_street_skips_the_neighborhood(self):
        self.get("street=Red+Hook&borough=Brooklyn&as=street")
        self.assertNotIn(place_search.NEIGHBORHOODS_URL, [u for u, _ in self.calls])

    def test_a_borough_from_the_box_or_the_menu(self):
        for query in ("street=bronx", "street=&borough=Bronx"):
            with self.subTest(query=query):
                status, body = self.get(query)
                self.assertEqual(status, 200)
                self.assertIn("Community boards", body)
                self.assertIn("/resources?borough=Bronx&cd=205", body)
                self.assertNotIn("Representatives in this area", body)

    def test_errors(self):
        for query, status, text in (
            ("street=90210", 400, "5-digit NYC ZIP code"),
            ("street=10099", 404, "We couldn't find that ZIP code"),
            ("street=&borough=", 400, "Enter a street, neighborhood, ZIP code or borough."),
        ):
            with self.subTest(query=query):
                got, body = self.get(query)
                self.assertEqual(got, status)
                self.assertIn(text, body)
        self.assertEqual(self.get("street=10457", fail=("64uk-42ks",))[0], 503)

    def test_street_and_borough_is_unchanged(self):
        status, body = self.get("street=echo+pl&borough=Bronx")
        self.assertEqual(status, 200)
        self.assertIn("Echo Place, Bronx", body)
        self.assertIn("Homes on this street", body)
        self.assertIn("This street crosses more than one district", body)

    def test_the_form_says_what_it_takes_and_needs_no_borough(self):
        body = html.unescape(_client().get("/").get_data(as_text=True))
        self.assertIn(">Street, neighborhood or ZIP code</label>", body)
        self.assertIn('id="street-hint">For example: Echo Place, Fordham or 10457</p>', body)
        self.assertIn('aria-describedby="street-hint"', body)
        self.assertIn("Search by address", body)


if __name__ == "__main__":
    unittest.main()
