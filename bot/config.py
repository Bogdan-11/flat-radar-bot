from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent


@dataclass(slots=True)
class AppConfig:
    bot_token: str
    allowed_user_ids: list[int]
    admin_chat_id: int
    db_path: Path
    raw: dict[str, Any]
    presets: dict[str, Any] = field(default_factory=dict)

    @property
    def country_code(self) -> str:
        return str(self.raw.get("profile", {}).get("country_code", "BY")).upper()

    @property
    def city(self) -> str:
        return str(self.raw.get("profile", {}).get("city", "minsk")).lower()

    @property
    def display_currency(self) -> str:
        return str(self.raw.get("profile", {}).get("display_currency", "BYN")).upper()

    @property
    def secondary_currency(self) -> str:
        return str(self.raw.get("profile", {}).get("secondary_currency", "USD")).upper()

    @property
    def map_webapp_url(self) -> str:
        env_url = os.getenv("MAP_WEBAPP_URL", "").strip()
        if env_url:
            return env_url
        return str(self.raw.get("geo", {}).get("map_webapp_url", "")).strip()

    @property
    def default_center(self) -> tuple[float, float]:
        c = self.raw.get("geo", {}).get("default_center", [53.9006, 27.5590])
        return float(c[0]), float(c[1])

    @property
    def default_zoom(self) -> int:
        return int(self.raw.get("geo", {}).get("default_zoom", 11))

    @property
    def enabled_providers(self) -> list[str]:
        return list(self.raw.get("providers", {}).get("enabled", []))

    @property
    def http_client_mode(self) -> str:
        return str(self.raw.get("providers", {}).get("http_client", "auto")).lower()

    @property
    def proxy_url(self) -> str:
        return str(self.raw.get("providers", {}).get("proxy_url", "")).strip()

    @property
    def poll_interval_minutes(self) -> int:
        return max(5, int(self.raw.get("providers", {}).get("poll_interval_minutes", 20)))

    @property
    def verify_interval_hours(self) -> int:
        return max(1, int(self.raw.get("providers", {}).get("verify_interval_hours", 6)))

    @property
    def verify_batch_size(self) -> int:
        return max(5, int(self.raw.get("providers", {}).get("verify_batch_size", 25)))

    @property
    def archive_delete_after_days(self) -> int:
        return max(1, int(self.raw.get("providers", {}).get("archive_delete_after_days", 14)))

    @property
    def max_pages_per_source(self) -> int:
        return max(1, int(self.raw.get("providers", {}).get("max_pages_per_source", 8)))

    @property
    def quiet_hours(self) -> str:
        return str(self.raw.get("notifications", {}).get("quiet_hours", "23:00-08:00"))

    @property
    def sniper_min_score(self) -> float:
        return float(self.raw.get("notifications", {}).get("sniper_min_score", 80))

    @property
    def sniper_min_discount_pct(self) -> float:
        return float(self.raw.get("notifications", {}).get("sniper_min_discount_pct", 10))

    @property
    def backup_interval_days(self) -> int:
        return max(1, int(self.raw.get("notifications", {}).get("backup_interval_days", 7)))

    def default_runtime_settings(self) -> dict[str, Any]:
        b = self.raw.get("budget", {})
        f = self.raw.get("filters", {})
        g = self.raw.get("geo", {})
        liq = self.raw.get("liquidity", {})
        return {
            "country_code": self.country_code,
            "city": self.city,
            "currency": str(b.get("currency", self.display_currency)).upper(),
            "target_min": float(b.get("target_min", 270000)),
            "target_max": float(b.get("target_max", 300000)),
            "watch_buffer_max": float(b.get("watch_buffer_max", 320000)),
            "min_price_change_pct": float(b.get("min_price_change_pct", 1.5)),
            "market_type": str(f.get("market_type", "secondary")),
            "exclude_first_floor": bool(f.get("exclude_first_floor", True)),
            "exclude_last_floor": bool(f.get("exclude_last_floor", True)),
            "allow_edge_floor_with_discount": bool(f.get("allow_edge_floor_with_discount", True)),
            "edge_floor_min_discount_pct": float(f.get("edge_floor_min_discount_pct", 10.0)),
            "min_rooms": int(f.get("min_rooms", 1)),
            "max_rooms": int(f.get("max_rooms", 4)),
            "min_area_total": float(f.get("min_area_total", 25.0)),
            "min_area_living": float(f.get("min_area_living", 0.0)),
            "include_auctions": bool(f.get("include_auctions", True)),
            "sort_by": str(f.get("sort_by", "score_desc")),
            "metro_radius_m": int(g.get("metro_radius_m", 1200)),
            "geo_preset": str(g.get("geo_preset", "expanded_liquid")),
            "rental_tax_mode": str(liq.get("rental_tax_mode", "fixed_per_room")),
            "rental_tax_value": float(liq.get("rental_tax_value", 56.0)),
            "alert_min_score": float(liq.get("alert_min_score", 65.0)),
            "paused": False,
        }


def load_config(config_path: str | Path | None = None, require_token: bool = True) -> AppConfig:
    load_dotenv(BASE_DIR / ".env")
    cfg_file = Path(config_path) if config_path else (BASE_DIR / "config.yaml")
    if not cfg_file.exists():
        cfg_file = BASE_DIR / "config.example.yaml"

    with open(cfg_file, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if require_token and (not bot_token or "REPLACE_WITH" in bot_token):
        raise RuntimeError(
            "Не задан BOT_TOKEN в файле .env. Скопируйте .env.example в .env и впишите токен от @BotFather."
        )

    ids_raw = os.getenv("ALLOWED_USER_IDS", "").strip()
    allowed_ids = [int(x.strip()) for x in ids_raw.split(",") if x.strip().lstrip("-").isdigit()]

    admin_raw = os.getenv("ADMIN_CHAT_ID", "").strip()
    if admin_raw and admin_raw.lstrip("-").isdigit():
        admin_chat_id = int(admin_raw)
    elif allowed_ids:
        admin_chat_id = allowed_ids[0]
    else:
        admin_chat_id = 0

    presets: dict[str, Any] = {}
    preset_rel = raw.get("geo", {}).get("preset_zones_file", "presets/minsk_zones.json")
    preset_file = BASE_DIR / preset_rel
    if preset_file.exists():
        with open(preset_file, "r", encoding="utf-8") as pf:
            presets = json.load(pf)

    db_dir = BASE_DIR / "data"
    db_dir.mkdir(parents=True, exist_ok=True)
    return AppConfig(
        bot_token=bot_token,
        allowed_user_ids=allowed_ids,
        admin_chat_id=admin_chat_id,
        db_path=db_dir / "flatradar.db",
        raw=raw,
        presets=presets,
    )
