from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass(slots=True)
class RawListing:
    """Сырое объявление, возвращаемое любым провайдером (классифайд или аукцион)."""
    source: str
    external_id: str
    url: str
    title: str
    price_orig: float
    currency_orig: str = "BYN"
    city: str = "minsk"
    country_code: str = "BY"
    district: str = ""
    address: str = ""
    metro_name: str = ""
    metro_dist_m: Optional[int] = None
    rooms: Optional[int] = None
    area_total: Optional[float] = None
    area_living: Optional[float] = None
    area_kitchen: Optional[float] = None
    floor: Optional[int] = None
    floors_total: Optional[int] = None
    year_built: Optional[int] = None
    wall_type: str = ""
    repair_state: str = ""
    is_secondary: bool = True
    is_auction: bool = False
    is_owner: bool = False
    lat: Optional[float] = None
    lon: Optional[float] = None
    description: str = ""
    auction_deposit: Optional[float] = None
    auction_deadline: str = ""
    auction_risks: str = ""


@dataclass(slots=True)
class SearchZone:
    """Пользовательская геозона (полигон, круг или прямоугольник)."""
    id: Optional[int]
    name: str
    zone_type: str  # 'p' | 'c' | 'b'
    min_lat: float
    max_lat: float
    min_lon: float
    max_lon: float
    payload_json: str
    enabled: bool = True


@dataclass(slots=True)
class ScoreBreakdown:
    """Разбивка 100-балльного индекса ликвидности."""
    total: float
    transport: float
    price_value: float
    building_floor: float
    rental_repair: float
    purity_auction: float
    discount_pct: float = 0.0
    est_rent_month_base: float = 0.0
    net_yield_pct: float = 0.0
    payback_years: float = 0.0
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class VerifyResult:
    """Результат прямой проверки актуальности объявления."""
    state: str  # 'ACTIVE' | 'ARCHIVED' | 'TRANSIENT_ERROR'
    reason: str = ""
    new_price: Optional[float] = None
    new_currency: Optional[str] = None
