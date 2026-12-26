from __future__ import annotations

import json
import unittest
from pathlib import Path

from bot.geo import decode_polyline, encode_polyline, matches_geo_filter, parse_webapp_zones, point_in_polygon
from bot.scorer import compute_liquidity_score, detect_auction_risks

PRESETS_FILE = Path(__file__).resolve().parent.parent / "presets" / "minsk_zones.json"


class TestGeoAndMap(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.presets = json.loads(PRESETS_FILE.read_text(encoding="utf-8"))

    def test_polyline_roundtrip_and_webapp_payload(self):
        poly = [
            [53.87667, 27.49694],
            [53.88667, 27.51472],
            [53.93444, 27.65083],
            [53.91000, 27.66000],
            [53.87667, 27.49694],
        ]
        enc = encode_polyline(poly)
        dec = decode_polyline(enc)
        self.assertEqual(len(dec), len(poly))
        for (a_lat, a_lon), (b_lat, b_lon) in zip(poly, dec):
            self.assertAlmostEqual(a_lat, b_lat, places=4)
            self.assertAlmostEqual(a_lon, b_lon, places=4)

        raw = json.dumps({
            "v": 1,
            "zones": [
                {"t": "p", "pl": enc},
                {"t": "c", "lat": 53.9006, "lon": 27.5590, "r": 1200},
                {"t": "b", "s": 53.85, "w": 27.45, "n": 53.95, "e": 27.68},
            ],
        })
        self.assertLess(len(raw.encode("utf-8")), 4096)
        zones = parse_webapp_zones(raw)
        self.assertEqual(len(zones), 3)
        self.assertEqual([z.zone_type for z in zones], ["p", "c", "b"])

    def test_point_in_polygon_and_minsk_blue_line(self):
        sq = [[53.88, 27.50], [53.88, 27.60], [53.93, 27.60], [53.93, 27.50]]
        self.assertTrue(point_in_polygon(53.90, 27.55, sq))
        self.assertFalse(point_in_polygon(53.80, 27.55, sq))

        ok, st, dist, grp, _ = matches_geo_filter(53.8875, 27.5150, "", "blue_core", 1200, self.presets, [], "minsk")
        self.assertTrue(ok)
        self.assertEqual(st, "Грушевка")
        self.assertIsNotNone(dist)
        self.assertLess(dist, 300)
        self.assertEqual(grp, "blue_core")

        ok_blue, *_ = matches_geo_filter(53.9070, 27.4360, "", "blue_core", 1200, self.presets, [], "minsk")
        ok_exp, st_exp, *_ = matches_geo_filter(53.9070, 27.4360, "", "expanded_liquid", 1200, self.presets, [], "minsk")
        self.assertFalse(ok_blue)
        self.assertTrue(ok_exp)
        self.assertEqual(st_exp, "Каменная Горка")


class TestScorerAndRisks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.presets = json.loads(PRESETS_FILE.read_text(encoding="utf-8"))

    def test_risk_detector_and_penalties(self):
        risks = detect_auction_risks("Продаётся 1/2 доли квартиры, зарегистрированы 2 человека, наложен арест.")
        self.assertIn("доля", risks)
        self.assertIn("прописанные", risks)
        self.assertIn("обременение/арест", risks)

        settings = {"rental_tax_mode": "fixed_per_room", "rental_tax_value": 53.0}
        clean = compute_liquidity_score(
            price_base=275000, price_usd=91160, area_total=45.0, area_living=27.0,
            rooms=2, floor=5, floors_total=9, year_built=2016, wall_type="Каркасно-блочный",
            repair_state="Хороший ремонт", metro_dist_m=450, metro_bonus=3.0,
            is_owner=True, is_auction=False, auction_risks="", city="minsk",
            district="Фрунзенский", currency="BYN", local_median_usd_m2=2170,
            presets=self.presets, settings=settings,
        )
        risky_auc = compute_liquidity_score(
            price_base=220000, price_usd=72930, area_total=45.0, area_living=27.0,
            rooms=2, floor=5, floors_total=9, year_built=1970, wall_type="Панельный",
            repair_state="Требует ремонта", metro_dist_m=1400, metro_bonus=1.0,
            is_owner=False, is_auction=True, auction_risks="прописанные, обременение/арест",
            city="minsk", district="Фрунзенский", currency="BYN", local_median_usd_m2=2170,
            presets=self.presets, settings=settings,
        )
        self.assertGreater(clean.total, 75.0)
        self.assertLess(risky_auc.total, 65.0)
        self.assertGreater(clean.net_yield_pct, 4.5)


class TestCallbackLimits(unittest.TestCase):
    def test_all_callback_templates_under_64_bytes(self):
        samples = [
            "m:home", "m:sites", "m:top10", "m:auc:999", "m:dists", "m:set", "m:exp",
            "m:crm:999", "m:drops", "m:clr", "m:stat",
            "site:auc_eauction:999", "dst:99:999", "zn:9999:999",
            "set:bgt", "set:loc", "set:srt", "set:geo", "set:flr", "set:auc",
            "srt:area_living_desc", "geo:expanded_liquid",
            "exp:xlsx", "exp:csv", "exp:html", "exp:map",
            "clr:ask:archived", "clr:go:archived",
            "crm:s:999999", "crm:n:999999", "crm:h:999999", "calc:999999",
        ]
        for cb in samples:
            self.assertLessEqual(len(cb.encode("utf-8")), 64, f"Callback too long: {cb}")


if __name__ == "__main__":
    unittest.main()
