from __future__ import annotations

import json
import unittest
from pathlib import Path

from bot.geo import (
    decode_polyline,
    distance_to_center_m,
    encode_polyline,
    matches_geo_filter,
    parse_webapp_zones,
    point_in_polygon,
)
from bot.scorer import compute_liquidity_score, detect_auction_risks, evaluate_edge_floor_filter

PRESETS_FILE = Path(__file__).resolve().parent.parent / "presets" / "minsk_zones.json"


class TestGeoAndMap(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.presets = json.loads(PRESETS_FILE.read_text(encoding="utf-8"))

    def test_polyline_roundtrip_and_webapp_payload(self):
        poly = [
            [53.87667, 27.49694], [53.88667, 27.51472],
            [53.93444, 27.65083], [53.91000, 27.66000], [53.87667, 27.49694],
        ]
        enc = encode_polyline(poly)
        dec = decode_polyline(enc)
        self.assertEqual(len(dec), len(poly))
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
        self.assertEqual([z.zone_type for z in zones], ["p", "c", "b"])

    def test_vera_khoruzhey_included_everywhere(self):
        ok1, *_ = matches_geo_filter(53.9174, 27.5783, "", "blue_core", 1200, self.presets, [], "minsk", "ул. Веры Хоружей, 5Г")
        ok2, *_ = matches_geo_filter(53.9217, 27.5658, "", "blue_core", 1200, self.presets, [], "minsk", "ул. Веры Хоружей, 32")
        ok3, *_ = matches_geo_filter(53.9235, 27.5532, "", "blue_core", 1200, self.presets, [], "minsk", "ул. Веры Хоружей, 46к1")
        ok4, *_ = matches_geo_filter(None, None, "", "blue_core", 1200, self.presets, [], "minsk", "г. Минск, ул. Веры Хоружей, 24")
        self.assertTrue(all([ok1, ok2, ok3, ok4]))

    def test_minsk_blue_core_vs_expanded(self):
        ok_blue, *_ = matches_geo_filter(53.9070, 27.4360, "", "blue_core", 1200, self.presets, [], "minsk")
        ok_exp, st_exp, _, grp, bonus = matches_geo_filter(53.9070, 27.4360, "", "expanded_liquid", 1200, self.presets, [], "minsk")
        self.assertFalse(ok_blue)
        self.assertTrue(ok_exp)
        self.assertEqual(st_exp, "Каменная Горка")
        self.assertEqual(grp, "red_outer")
        self.assertLess(bonus, 0.0)


class TestEdgeFloorDiscountCriterion(unittest.TestCase):
    def test_first_and_last_floor_require_reduced_price_per_m2(self):
        settings = {
            "exclude_first_floor": True,
            "exclude_last_floor": True,
            "allow_edge_floor_with_discount": True,
            "edge_floor_min_discount_pct": 10.0,
        }
        ref_med = 2400.0  # $/м² средних этажей

        # 1) 1-й этаж, цена $2 088/м² (-13% к медиане) -> ПРОХОДИТ
        ok1, lbl1, disc1 = evaluate_edge_floor_filter(
            floor=1, floors_total=9, price_usd=83520, area_total=40.0, ref_median_usd_m2=ref_med, settings=settings
        )
        self.assertTrue(ok1)
        self.assertEqual(lbl1, "1-й этаж")
        self.assertAlmostEqual(disc1, 13.0, places=1)

        # 2) 1-й этаж, цена $2 280/м² (-5% к медиане) -> ОТСЕИВАЕТСЯ (недостаточная скидка)
        ok2, _, disc2 = evaluate_edge_floor_filter(
            floor=1, floors_total=9, price_usd=91200, area_total=40.0, ref_median_usd_m2=ref_med, settings=settings
        )
        self.assertFalse(ok2)
        self.assertAlmostEqual(disc2, 5.0, places=1)

        # 3) Последний этаж (9/9), цена $2 112/м² (-12% к медиане) -> ПРОХОДИТ
        ok3, lbl3, disc3 = evaluate_edge_floor_filter(
            floor=9, floors_total=9, price_usd=84480, area_total=40.0, ref_median_usd_m2=ref_med, settings=settings
        )
        self.assertTrue(ok3)
        self.assertEqual(lbl3, "Последний этаж")
        self.assertAlmostEqual(disc3, 12.0, places=1)

        # 4) Средний этаж (5/9), цена $2 450/м² (+2% выше медианы) -> ПРОХОДИТ (не крайний этаж)
        ok4, _, _ = evaluate_edge_floor_filter(
            floor=5, floors_total=9, price_usd=98000, area_total=40.0, ref_median_usd_m2=ref_med, settings=settings
        )
        self.assertTrue(ok4)

        # 5) 1-й этаж без известной площади -> ОТСЕИВАЕТСЯ (невозможно проверить $/м²)
        ok5, _, _ = evaluate_edge_floor_filter(
            floor=1, floors_total=9, price_usd=75000, area_total=None, ref_median_usd_m2=ref_med, settings=settings
        )
        self.assertFalse(ok5)

        # 6) Строгий режим (allow_edge_floor_with_discount=False) -> ОТСЕИВАЕТСЯ даже со скидкой -25%
        strict_settings = dict(settings, allow_edge_floor_with_discount=False)
        ok6, _, _ = evaluate_edge_floor_filter(
            floor=1, floors_total=9, price_usd=72000, area_total=40.0, ref_median_usd_m2=ref_med, settings=strict_settings
        )
        self.assertFalse(ok6)


class TestScorerPriorityAndTax(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.presets = json.loads(PRESETS_FILE.read_text(encoding="utf-8"))

    def test_center_vokzal_and_vera_khoruzhey_beat_kamennaya_gorka(self):
        settings = {"rental_tax_mode": "fixed_per_room", "rental_tax_value": 56.0}
        d_vokzal = distance_to_center_m(53.8917, 27.5478, self.presets)
        vokzal = compute_liquidity_score(
            price_base=285000, price_usd=94510, area_total=42.0, area_living=25.0,
            rooms=2, floor=5, floors_total=9, year_built=2008, wall_type="Кирпичный",
            repair_state="Хороший ремонт", metro_dist_m=450, metro_bonus=4.0,
            is_owner=True, is_auction=False, auction_risks="", city="minsk",
            district="Московский", currency="BYN", local_median_usd_m2=2320,
            presets=self.presets, settings=settings, center_dist_m=d_vokzal, metro_name="Площадь Ленина",
        )
        d_vh = distance_to_center_m(53.9217, 27.5658, self.presets)
        vera_kh = compute_liquidity_score(
            price_base=285000, price_usd=94510, area_total=42.0, area_living=25.0,
            rooms=2, floor=5, floors_total=9, year_built=2008, wall_type="Кирпичный",
            repair_state="Хороший ремонт", metro_dist_m=550, metro_bonus=4.0,
            is_owner=True, is_auction=False, auction_risks="", city="minsk",
            district="Советский", currency="BYN", local_median_usd_m2=2440,
            presets=self.presets, settings=settings, center_dist_m=d_vh, metro_name="Комаровка / ул. В. Хоружей",
        )
        d_kg = distance_to_center_m(53.9070, 27.4353, self.presets)
        kam_gorka = compute_liquidity_score(
            price_base=285000, price_usd=94510, area_total=45.0, area_living=26.0,
            rooms=2, floor=5, floors_total=9, year_built=2016, wall_type="Панельный",
            repair_state="Хороший ремонт", metro_dist_m=450, metro_bonus=-4.0,
            is_owner=True, is_auction=False, auction_risks="", city="minsk",
            district="Фрунзенский", currency="BYN", local_median_usd_m2=2170,
            presets=self.presets, settings=settings, center_dist_m=d_kg, metro_name="Каменная Горка",
        )
        self.assertGreater(d_kg, 7200)
        self.assertLess(d_vokzal, 500)
        self.assertGreater(vokzal.total, kam_gorka.total + 12.0)
        self.assertGreater(vera_kh.total, kam_gorka.total + 10.0)

    def test_risk_detector_and_penalties(self):
        risks = detect_auction_risks("Продаётся 1/2 доли квартиры, зарегистрированы 2 человека, наложен арест.")
        self.assertIn("доля", risks)
        self.assertIn("прописанные", risks)
        self.assertIn("обременение/арест", risks)


class TestCallbackLimits(unittest.TestCase):
    def test_all_callback_templates_under_64_bytes(self):
        samples = [
            "m:home", "m:sites", "m:top10", "m:auc:999", "m:dists", "m:set", "m:exp",
            "m:crm:999", "m:drops", "m:clr", "m:stat",
            "site:auc_eauction:999", "dst:99:999", "zn:9999:999",
            "set:bgt", "set:loc", "set:srt", "set:geo", "set:flr", "set:auc",
            "flr:strict", "flr:d8", "flr:d10", "flr:d15", "flr:all",
            "srt:area_living_desc", "geo:expanded_liquid",
            "exp:xlsx", "exp:csv", "exp:html", "exp:map",
            "clr:ask:archived", "clr:go:archived",
            "crm:s:999999", "crm:n:999999", "crm:h:999999", "calc:999999",
        ]
        for cb in samples:
            self.assertLessEqual(len(cb.encode("utf-8")), 64)




class TestParsersAndPrimpFix(unittest.TestCase):
    def test_domovita_real_card_parsing(self):
        from providers.by.domovita import parse_domovita_card_text
        sample = (
            "Все фото 294 011 р. Цена за м2: 6 150 р. ≈ 97 779 $ 2 046 $/м2 "
            "1-комнатная квартира, Минск, ул. Выготского, д. 39. Центральный район "
            "1-комн. кв 40.1. 20.7. 7.2 м2 5 этаж из 10."
        )
        parsed = parse_domovita_card_text(sample)
        self.assertEqual(parsed["price_orig"], 294011.0)
        self.assertEqual(parsed["currency_orig"], "BYN")
        self.assertEqual(parsed["rooms"], 1)
        self.assertAlmostEqual(parsed["area_total"], 40.1)
        self.assertAlmostEqual(parsed["area_living"], 20.7)
        self.assertEqual(parsed["floor"], 5)
        self.assertEqual(parsed["floors_total"], 10)
        self.assertEqual(parsed["district"], "Центральный")


if __name__ == "__main__":
    unittest.main()
