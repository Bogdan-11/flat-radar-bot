from __future__ import annotations

import json
import math
from typing import Any, Optional

from bot.models import SearchZone

EARTH_RADIUS_M = 6_371_000.0


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def point_in_polygon(lat: float, lon: float, polygon: list[list[float]]) -> bool:
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        yi, xi = polygon[i][0], polygon[i][1]
        yj, xj = polygon[j][0], polygon[j][1]
        intersects = ((yi > lat) != (yj > lat)) and (
            lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi
        )
        if intersects:
            inside = not inside
        j = i
    return inside


def circle_bbox(lat: float, lon: float, radius_m: float) -> tuple[float, float, float, float]:
    dlat = math.degrees(radius_m / EARTH_RADIUS_M)
    cos_lat = max(0.05, math.cos(math.radians(lat)))
    dlon = math.degrees(radius_m / (EARTH_RADIUS_M * cos_lat))
    return lat - dlat, lat + dlat, lon - dlon, lon + dlon


def encode_polyline(points: list[tuple[float, float] | list[float]]) -> str:
    def _enc(num: int) -> str:
        s = num << 1
        if num < 0:
            s = ~s
        out = []
        while s >= 0x20:
            out.append(chr((0x20 | (s & 0x1F)) + 63))
            s >>= 5
        out.append(chr(s + 63))
        return "".join(out)

    prev_lat, prev_lon = 0, 0
    parts: list[str] = []
    for lat, lon in points:
        ilat, ilon = round(lat * 1e5), round(lon * 1e5)
        parts.append(_enc(ilat - prev_lat))
        parts.append(_enc(ilon - prev_lon))
        prev_lat, prev_lon = ilat, ilon
    return "".join(parts)


def decode_polyline(encoded: str) -> list[list[float]]:
    points: list[list[float]] = []
    idx, lat, lon, length = 0, 0, 0, len(encoded)
    while idx < length:
        for is_lon in (False, True):
            shift, result = 0, 0
            while idx < length:
                b = ord(encoded[idx]) - 63
                idx += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if (result & 1) else (result >> 1)
            if is_lon:
                lon += delta
            else:
                lat += delta
        points.append([round(lat / 1e5, 5), round(lon / 1e5, 5)])
    return points


def _valid_coord(lat: float, lon: float) -> bool:
    return -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0


def parse_webapp_zones(raw_data: str) -> list[SearchZone]:
    if not raw_data or len(raw_data.encode("utf-8")) > 4096:
        raise ValueError("Превышен допустимый размер пакета (4096 байт).")
    obj = json.loads(raw_data)
    if not isinstance(obj, dict) or not isinstance(obj.get("zones"), list):
        raise ValueError("Некорректный формат данных карты.")

    result: list[SearchZone] = []
    for idx, z in enumerate(obj["zones"][:10], start=1):
        if not isinstance(z, dict):
            continue
        zt = z.get("t")
        if zt == "c":
            lat, lon, r = float(z["lat"]), float(z["lon"]), float(z["r"])
            if not _valid_coord(lat, lon) or not (100.0 <= r <= 100_000.0):
                raise ValueError("Координаты или радиус круга вне допустимых границ.")
            min_lat, max_lat, min_lon, max_lon = circle_bbox(lat, lon, r)
            result.append(SearchZone(None, f"Круг #{idx} ({r/1000:.1f} км)", "c", min_lat, max_lat, min_lon, max_lon, json.dumps({"lat": lat, "lon": lon, "r": r})))
        elif zt == "b":
            s, w, n, e = float(z["s"]), float(z["w"]), float(z["n"]), float(z["e"])
            if not (_valid_coord(s, w) and _valid_coord(n, e)):
                raise ValueError("Координаты прямоугольника вне допустимых границ.")
            min_lat, max_lat = min(s, n), max(s, n)
            min_lon, max_lon = min(w, e), max(w, e)
            result.append(SearchZone(None, f"Область #{idx}", "b", min_lat, max_lat, min_lon, max_lon, json.dumps({"s": min_lat, "w": min_lon, "n": max_lat, "e": max_lon})))
        elif zt == "p":
            if "pl" in z:
                pts = decode_polyline(str(z["pl"]))
            elif "pts" in z and isinstance(z["pts"], list):
                pts = [[float(p[0]), float(p[1])] for p in z["pts"]]
            else:
                continue
            if len(pts) < 3 or len(pts) > 1500:
                raise ValueError("Полигон должен содержать от 3 до 1500 вершин.")
            for plat, plon in pts:
                if not _valid_coord(plat, plon):
                    raise ValueError("Координаты полигона вне допустимых границ.")
            lats = [p[0] for p in pts]
            lons = [p[1] for p in pts]
            result.append(SearchZone(None, f"Полигон #{idx} ({len(pts)} т.)", "p", min(lats), max(lats), min(lons), max(lons), json.dumps(pts)))
    if not result:
        raise ValueError("В пакете не найдено ни одной валидной зоны.")
    return result


def point_in_zone(lat: float, lon: float, zone: SearchZone) -> bool:
    if not (zone.min_lat <= lat <= zone.max_lat and zone.min_lon <= lon <= zone.max_lon):
        return False
    if zone.zone_type == "b":
        return True
    data = json.loads(zone.payload_json)
    if zone.zone_type == "c":
        return haversine_m(lat, lon, float(data["lat"]), float(data["lon"])) <= float(data["r"])
    if zone.zone_type == "p":
        return point_in_polygon(lat, lon, data)
    return False


def distance_to_center_m(lat: Optional[float], lon: Optional[float], presets: dict[str, Any]) -> Optional[int]:
    """Минимальное расстояние в метрах до центра / ЖД-вокзала (пл. Ленина / Октябрьская)."""
    if lat is None or lon is None:
        return None
    anchors = presets.get("center_anchors") or [{"lat": 53.8906, "lon": 27.5508}, {"lat": 53.9017, "lon": 27.5608}]
    return int(round(min(haversine_m(lat, lon, float(a["lat"]), float(a["lon"])) for a in anchors)))


def find_nearest_metro(
    lat: Optional[float],
    lon: Optional[float],
    presets: dict[str, Any],
    allowed_groups: Optional[list[str]] = None,
) -> tuple[str, Optional[int], str, float]:
    if lat is None or lon is None:
        return "", None, "", 0.0
    groups = presets.get("metro_groups", {})
    best_name, best_dist, best_group, best_bonus = "", None, "", 0.0
    for gkey, gdata in groups.items():
        if allowed_groups and gkey not in allowed_groups:
            continue
        bonus = float(gdata.get("bonus", 0.0))
        for st in gdata.get("stations", []):
            d = haversine_m(lat, lon, float(st["lat"]), float(st["lon"]))
            if best_dist is None or d < best_dist:
                best_dist, best_name, best_group, best_bonus = d, str(st["name"]), gkey, bonus
    if best_dist is None:
        return "", None, "", 0.0
    return best_name, int(round(best_dist)), best_group, best_bonus


def matches_geo_filter(
    lat: Optional[float],
    lon: Optional[float],
    metro_name_raw: str,
    geo_preset: str,
    metro_radius_m: int,
    presets: dict[str, Any],
    custom_zones: list[SearchZone],
    city: str,
    address_raw: str = "",
) -> tuple[bool, str, Optional[int], str, float]:
    active_zones = [z for z in custom_zones if z.enabled]

    if geo_preset == "all_city":
        st, dist, grp, bonus = find_nearest_metro(lat, lon, presets) if city == "minsk" else ("", None, "", 0.0)
        return True, st or metro_name_raw, dist, grp, bonus

    if geo_preset == "map_zones":
        if not active_zones:
            st, dist, grp, bonus = find_nearest_metro(lat, lon, presets) if city == "minsk" else ("", None, "", 0.0)
            return True, st or metro_name_raw, dist, grp, bonus
        if lat is None or lon is None:
            return False, metro_name_raw, None, "", 0.0
        for z in active_zones:
            if point_in_zone(lat, lon, z):
                st, dist, grp, bonus = find_nearest_metro(lat, lon, presets) if city == "minsk" else ("", None, "", 0.0)
                return True, st or metro_name_raw, dist, grp or f"zone:{z.name}", bonus
        return False, metro_name_raw, None, "", 0.0

    if city != "minsk":
        if active_zones and lat is not None and lon is not None:
            return any(point_in_zone(lat, lon, z) for z in active_zones), metro_name_raw, None, "", 0.0
        return True, metro_name_raw, None, "", 0.0

    if active_zones and lat is not None and lon is not None:
        for z in active_zones:
            if point_in_zone(lat, lon, z):
                st, dist, grp, bonus = find_nearest_metro(lat, lon, presets)
                return True, st or metro_name_raw, dist, grp or f"zone:{z.name}", max(bonus, 2.0)

    # Приоритетные улицы (например, ул. Веры Хоружей / Комаровка) всегда проходят даже без координат
    addr_low = f"{address_raw} {metro_name_raw}".lower()
    for p_str in presets.get("priority_streets", []):
        if p_str in addr_low:
            if lat is not None and lon is not None:
                st, dist, grp, bonus = find_nearest_metro(lat, lon, presets)
                return True, st or "Комаровка / ул. В. Хоружей", dist, grp or "blue_core", max(bonus, 3.0)
            return True, "Комаровка / ул. В. Хоружей", 600, "blue_core", 3.5

    allowed = (
        ["blue_core"]
        if geo_preset == "blue_core"
        else ["blue_core", "blue_ends", "red_inner", "red_outer", "green_active", "green_2028"]
    )
    if lat is not None and lon is not None:
        st, dist, grp, bonus = find_nearest_metro(lat, lon, presets, allowed_groups=allowed)
        if dist is not None and dist <= metro_radius_m:
            return True, st, dist, grp, bonus
        return False, st or metro_name_raw, dist, grp, bonus

    # Fallback по названию станции (если у сайта нет координат в списке)
    if metro_name_raw:
        low = metro_name_raw.lower()
        for gkey in allowed:
            gdata = presets.get("metro_groups", {}).get(gkey, {})
            for st in gdata.get("stations", []):
                sname = str(st["name"]).split("(")[0].split("/")[0].strip().lower()
                if sname and sname in low:
                    return True, str(st["name"]), None, gkey, float(gdata.get("bonus", 0.0))
    return False, metro_name_raw, None, "", 0.0
