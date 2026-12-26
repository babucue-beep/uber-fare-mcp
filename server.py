"""Uber Fare MCP Server (India / INR) with weather-aware surge estimation.

Supports:
- Streamable HTTP transport at /mcp (official MCP Python SDK v2) for Render
- Optional stdio transport when run with `--stdio`
- Bearer token auth on /mcp when `MCP_API_KEY` is set
- Geocoding via OpenStreetMap Nominatim (or direct `lat, lng` coordinates)
- Driving distance & duration via OSRM with Haversine fallback
- Live weather & hourly precipitation forecast via Open-Meteo (free, no key)
- Optional live Uber Price Estimates API when `UBER_SERVER_TOKEN` is set
"""

from __future__ import annotations

import hmac
import logging
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

# ---------------------------------------------------------------------------
# Configuration & Constants
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("uber-fare-mcp")

DEFAULT_COUNTRY = os.getenv("DEFAULT_COUNTRY", "in").strip().lower()
TIMEZONE_NAME = os.getenv("TIMEZONE", "Asia/Kolkata").strip()
LOCAL_TZ = ZoneInfo(TIMEZONE_NAME)
UBER_SERVER_TOKEN = os.getenv("UBER_SERVER_TOKEN", "").strip()
MCP_API_KEY = os.getenv("MCP_API_KEY", "").strip()
REQUIRE_AUTH = os.getenv("REQUIRE_AUTH", "false").strip().lower() in {"1", "true", "yes"}
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT_SECONDS", "10.0"))
USER_AGENT = os.getenv(
    "HTTP_USER_AGENT",
    "uber-fare-mcp/1.0 (https://render.com; MCP fare estimator)",
)

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OSRM_URL = "https://router.project-osrm.org/route/v1/driving"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
UBER_PRICE_ESTIMATES_URL = "https://api.uber.com/v1.2/estimates/price"

# India (INR) baseline fare model — approximate metro averages.
# Each tier also specifies open-air exposure so weather advice can warn riders.
RIDE_TIERS: dict[str, dict[str, Any]] = {
    "moto": {
        "display_name": "Uber Moto",
        "capacity": 1,
        "base_fare": 20.0,
        "per_km": 7.0,
        "per_min": 1.0,
        "min_fare": 30.0,
        "speed_multiplier": 1.15,  # Bikes weave through traffic faster
        "avg_pickup_eta_min": 3,
        "enclosed": False,
        "description": "Two-wheeler bike taxi — fastest & cheapest for solo riders in dry weather.",
    },
    "auto": {
        "display_name": "Uber Auto",
        "capacity": 3,
        "base_fare": 30.0,
        "per_km": 11.0,
        "per_min": 1.5,
        "min_fare": 40.0,
        "speed_multiplier": 0.95,
        "avg_pickup_eta_min": 4,
        "enclosed": False,
        "description": "Three-wheeler auto-rickshaw — budget option for short city hops.",
    },
    "go": {
        "display_name": "Uber Go",
        "capacity": 4,
        "base_fare": 50.0,
        "per_km": 14.0,
        "per_min": 2.0,
        "min_fare": 65.0,
        "speed_multiplier": 1.0,
        "avg_pickup_eta_min": 5,
        "enclosed": True,
        "description": "Compact AC hatchback — reliable everyday cab for up to 4 passengers.",
    },
    "premier": {
        "display_name": "Uber Premier",
        "capacity": 4,
        "base_fare": 70.0,
        "per_km": 17.0,
        "per_min": 2.5,
        "min_fare": 95.0,
        "speed_multiplier": 1.0,
        "avg_pickup_eta_min": 6,
        "enclosed": True,
        "description": "Comfort AC sedan with top-rated drivers — ideal for business or airport trips.",
    },
    "xl": {
        "display_name": "Uber XL",
        "capacity": 6,
        "base_fare": 110.0,
        "per_km": 23.0,
        "per_min": 3.5,
        "min_fare": 160.0,
        "speed_multiplier": 0.95,
        "avg_pickup_eta_min": 8,
        "enclosed": True,
        "description": "Spacious AC SUV/MPV for up to 6 passengers or heavy luggage.",
    },
}

# Subtle regional pricing multipliers for major Indian metros
CITY_MULTIPLIERS: dict[str, float] = {
    "mumbai": 1.12,
    "bengaluru": 1.10,
    "bangalore": 1.10,
    "delhi": 1.00,
    "new delhi": 1.00,
    "gurgaon": 1.05,
    "gurugram": 1.05,
    "noida": 1.02,
    "hyderabad": 1.03,
    "chennai": 1.02,
    "pune": 1.00,
    "kolkata": 0.92,
    "ahmedabad": 0.94,
    "jaipur": 0.93,
    "kochi": 0.96,
    "chandigarh": 0.95,
}

# WMO weather interpretation codes from Open-Meteo
WMO_WEATHER_CODES: dict[int, tuple[str, str]] = {
    0: ("Clear sky", "clear"),
    1: ("Mainly clear", "clear"),
    2: ("Partly cloudy", "clear"),
    3: ("Overcast", "cloudy"),
    45: ("Fog", "fog"),
    48: ("Depositing rime fog", "fog"),
    51: ("Light drizzle", "light_rain"),
    53: ("Moderate drizzle", "light_rain"),
    55: ("Dense drizzle", "moderate_rain"),
    56: ("Light freezing drizzle", "light_rain"),
    57: ("Dense freezing drizzle", "moderate_rain"),
    61: ("Slight rain", "light_rain"),
    63: ("Moderate rain", "moderate_rain"),
    65: ("Heavy rain", "heavy_rain"),
    66: ("Light freezing rain", "moderate_rain"),
    67: ("Heavy freezing rain", "heavy_rain"),
    71: ("Slight snowfall", "moderate_rain"),
    73: ("Moderate snowfall", "heavy_rain"),
    75: ("Heavy snowfall", "heavy_rain"),
    77: ("Snow grains", "light_rain"),
    80: ("Slight rain showers", "light_rain"),
    81: ("Moderate rain showers", "moderate_rain"),
    82: ("Violent rain showers", "heavy_rain"),
    85: ("Slight snow showers", "moderate_rain"),
    86: ("Heavy snow showers", "heavy_rain"),
    95: ("Thunderstorm", "thunderstorm"),
    96: ("Thunderstorm with slight hail", "thunderstorm"),
    99: ("Thunderstorm with heavy hail", "thunderstorm"),
}

WEATHER_IMPACT: dict[str, dict[str, Any]] = {
    "clear": {"surge_add": 0.0, "eta_factor": 1.0, "severity": "none"},
    "cloudy": {"surge_add": 0.0, "eta_factor": 1.0, "severity": "none"},
    "heat": {"surge_add": 0.10, "eta_factor": 1.05, "severity": "low"},
    "wind": {"surge_add": 0.08, "eta_factor": 1.08, "severity": "low"},
    "fog": {"surge_add": 0.15, "eta_factor": 1.25, "severity": "moderate"},
    "light_rain": {"surge_add": 0.10, "eta_factor": 1.12, "severity": "low"},
    "moderate_rain": {"surge_add": 0.25, "eta_factor": 1.22, "severity": "moderate"},
    "heavy_rain": {"surge_add": 0.45, "eta_factor": 1.35, "severity": "high"},
    "thunderstorm": {"surge_add": 0.50, "eta_factor": 1.40, "severity": "high"},
}

COORD_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")
MAX_CACHE_ENTRIES = 256


class _TTLCache:
    """Simple bounded in-memory TTL cache for geocoding and weather responses."""

    def __init__(self, ttl_seconds: float, max_entries: int = MAX_CACHE_ENTRIES) -> None:
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._data: dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> Any | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if time.monotonic() > expires_at:
            self._data.pop(key, None)
            return None
        return value

    def set(self, key: str, value: Any) -> None:
        if len(self._data) >= self._max_entries:
            oldest_key = min(self._data, key=lambda k: self._data[k][0])
            self._data.pop(oldest_key, None)
        self._data[key] = (time.monotonic() + self._ttl, value)


_geocode_cache = _TTLCache(ttl_seconds=3600)
_weather_cache = _TTLCache(ttl_seconds=600)


# ---------------------------------------------------------------------------
# Geospatial, Routing, Weather & Pricing Helpers
# ---------------------------------------------------------------------------


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    earth_radius_km = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    return 2 * earth_radius_km * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _detect_city_multiplier(display_name: str) -> tuple[str | None, float]:
    lower = display_name.lower()
    for city, mult in CITY_MULTIPLIERS.items():
        if re.search(rf"\b{re.escape(city)}\b", lower):
            return city.title(), mult
    return None, 1.0


async def _resolve_location(
    query: str,
    client: httpx.AsyncClient,
    country_code: str = DEFAULT_COUNTRY,
) -> dict[str, Any]:
    """Parse 'lat, lng' or geocode a place name using OpenStreetMap Nominatim."""
    cleaned = query.strip()
    if not cleaned:
        raise ValueError("Location cannot be empty.")

    match = COORD_RE.match(cleaned)
    if match:
        lat, lon = float(match.group(1)), float(match.group(2))
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise ValueError(f"Coordinates out of range: {cleaned}")
        return {
            "query": cleaned,
            "lat": lat,
            "lon": lon,
            "display_name": f"{lat:.5f}, {lon:.5f}",
            "source": "coordinates",
        }

    cache_key = f"{country_code.lower()}:{cleaned.lower()}"
    cached = _geocode_cache.get(cache_key)
    if cached is not None:
        return cached

    headers = {"User-Agent": USER_AGENT, "Accept-Language": "en"}
    params_candidates: list[dict[str, Any]] = []
    if country_code:
        params_candidates.append(
            {"q": cleaned, "format": "json", "limit": 1, "countrycodes": country_code.lower()}
        )
    params_candidates.append({"q": cleaned, "format": "json", "limit": 1})

    last_error: str | None = None
    for params in params_candidates:
        try:
            resp = await client.get(NOMINATIM_URL, params=params, headers=headers)
            resp.raise_for_status()
            results = resp.json()
            if results:
                top = results[0]
                resolved = {
                    "query": cleaned,
                    "lat": float(top["lat"]),
                    "lon": float(top["lon"]),
                    "display_name": top.get("display_name", cleaned),
                    "source": "nominatim",
                }
                _geocode_cache.set(cache_key, resolved)
                return resolved
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            last_error = str(exc)
            logger.warning("Nominatim geocoding failed for %r: %s", cleaned, exc)

    if last_error:
        raise ValueError(
            f"Could not geocode '{cleaned}' (error: {last_error}). Try passing 'lat, lng' coordinates."
        )
    raise ValueError(
        f"Location '{cleaned}' not found. Try a more specific place name or 'lat, lng' coordinates."
    )


async def _get_route(
    pickup: dict[str, Any],
    dropoff: dict[str, Any],
    client: httpx.AsyncClient,
) -> dict[str, Any]:
    """Fetch driving distance & duration via OSRM, falling back to Haversine."""
    lat1, lon1 = pickup["lat"], pickup["lon"]
    lat2, lon2 = dropoff["lat"], dropoff["lon"]

    url = f"{OSRM_URL}/{lon1},{lat1};{lon2},{lat2}"
    params = {"overview": "false"}
    try:
        resp = await client.get(url, params=params, headers={"User-Agent": USER_AGENT})
        resp.raise_for_status()
        payload = resp.json()
        routes = payload.get("routes") or []
        if routes:
            route = routes[0]
            distance_km = max(0.2, float(route["distance"]) / 1000.0)
            duration_min = max(1.0, float(route["duration"]) / 60.0)
            return {
                "distance_km": round(distance_km, 2),
                "duration_min": round(duration_min, 1),
                "source": "osrm",
            }
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        logger.warning("OSRM routing failed, using Haversine fallback: %s", exc)

    straight_km = _haversine_km(lat1, lon1, lat2, lon2)
    road_km = max(0.2, straight_km * 1.32)
    # Typical Indian urban traffic speed ~22 km/h
    est_minutes = max(2.0, (road_km / 22.0) * 60.0)
    return {
        "distance_km": round(road_km, 2),
        "duration_min": round(est_minutes, 1),
        "source": "haversine_fallback",
    }


def _classify_weather_impact(
    weather_code: int,
    precipitation_mm: float = 0.0,
    wind_kmh: float = 0.0,
    temp_c: float | None = None,
) -> tuple[str, str, dict[str, Any]]:
    condition, category = WMO_WEATHER_CODES.get(weather_code, ("Unknown", "cloudy"))

    # Upgrade category when measured precipitation / wind / heat is notable
    if category in {"clear", "cloudy"}:
        if precipitation_mm >= 7.5:
            category = "heavy_rain"
        elif precipitation_mm >= 2.0:
            category = "moderate_rain"
        elif precipitation_mm > 0.1:
            category = "light_rain"
        elif wind_kmh >= 40.0:
            category = "wind"
        elif temp_c is not None and temp_c >= 42.0:
            category = "heat"
    elif category == "light_rain" and precipitation_mm >= 2.5:
        category = "moderate_rain"
    elif category == "moderate_rain" and precipitation_mm >= 7.5:
        category = "heavy_rain"

    impact = dict(WEATHER_IMPACT.get(category, WEATHER_IMPACT["clear"]))
    impact["category"] = category
    if temp_c is not None and temp_c >= 42.0 and category != "heat":
        impact["surge_add"] = round(min(0.60, impact["surge_add"] + 0.05), 2)
    return condition, category, impact


async def _fetch_weather(
    lat: float,
    lon: float,
    client: httpx.AsyncClient,
    include_hourly: bool = False,
) -> dict[str, Any]:
    """Fetch live weather (and optional 24h forecast) from Open-Meteo."""
    cache_key = f"{lat:.2f},{lon:.2f}:hourly={int(include_hourly)}"
    cached = _weather_cache.get(cache_key)
    if cached is not None:
        return cached

    params: dict[str, Any] = {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "current": (
            "temperature_2m,relative_humidity_2m,apparent_temperature,"
            "precipitation,rain,weather_code,wind_speed_10m,is_day"
        ),
        "timezone": TIMEZONE_NAME,
    }
    if include_hourly:
        params["hourly"] = "temperature_2m,precipitation_probability,precipitation,weather_code,wind_speed_10m"
        params["forecast_days"] = 2

    resp = await client.get(OPEN_METEO_URL, params=params, headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    data = resp.json()
    current = data.get("current", {})

    code = int(current.get("weather_code", 0) or 0)
    precip = float(current.get("precipitation", 0.0) or 0.0)
    wind = float(current.get("wind_speed_10m", 0.0) or 0.0)
    temp_c = current.get("temperature_2m")
    temp_val = float(temp_c) if temp_c is not None else None

    condition, category, impact = _classify_weather_impact(code, precip, wind, temp_val)

    advice = "Good driving conditions for all ride types."
    if category in {"heavy_rain", "thunderstorm"}:
        advice = "Heavy rain/storm — avoid Moto & Auto; expect higher surge and longer pickup/travel ETAs."
    elif category in {"moderate_rain", "light_rain"}:
        advice = "Rainy conditions — enclosed AC cabs (Go, Premier, XL) are recommended over Moto/Auto."
    elif category == "fog":
        advice = "Reduced visibility from fog — allow extra travel time."
    elif category == "heat":
        advice = "Extreme heat — AC cabs (Go, Premier, XL) recommended over Moto/Auto."
    elif category == "wind":
        advice = "Strong winds — exercise caution on Moto rides."

    result: dict[str, Any] = {
        "temperature_c": temp_val,
        "feels_like_c": current.get("apparent_temperature"),
        "humidity_pct": current.get("relative_humidity_2m"),
        "precipitation_mm": precip,
        "rain_mm": float(current.get("rain", 0.0) or 0.0),
        "wind_speed_kmh": wind,
        "weather_code": code,
        "condition": condition,
        "category": category,
        "is_day": bool(current.get("is_day", 1)),
        "observed_at": current.get("time"),
        "surge_adjustment": impact["surge_add"],
        "eta_factor": impact["eta_factor"],
        "severity": impact["severity"],
        "advice": advice,
        "source": "open-meteo",
    }

    if include_hourly and "hourly" in data:
        result["hourly"] = data["hourly"]

    _weather_cache.set(cache_key, result)
    return result


def _time_of_day_surge(hour: int, is_weekend: bool) -> tuple[float, str]:
    """Return (multiplier, label) for Indian city demand patterns."""
    hour = hour % 24
    if is_weekend:
        if 18 <= hour <= 22:
            return 1.25, "Weekend evening demand"
        if hour >= 23 or hour < 5:
            return 1.20, "Late-night surcharge"
        if 11 <= hour <= 17:
            return 1.05, "Moderate weekend afternoon"
        return 1.00, "Normal weekend off-peak"

    if 8 <= hour <= 10:
        return 1.30, "Weekday morning rush"
    if 17 <= hour <= 20:
        return 1.40, "Weekday evening peak"
    if hour == 21:
        return 1.20, "Post-evening demand"
    if hour >= 23 or hour < 5:
        return 1.20, "Late-night surcharge"
    if 11 <= hour <= 16:
        return 1.00, "Normal midday off-peak"
    return 1.05, "Light commute demand"


def _compute_surge(
    *,
    departure_hour: int | None,
    is_weekend: bool,
    weather: dict[str, Any] | None,
    override: float | None,
) -> dict[str, Any]:
    now_local = datetime.now(LOCAL_TZ)
    hour = now_local.hour if departure_hour is None else (departure_hour % 24)
    tod_mult, tod_label = _time_of_day_surge(hour, is_weekend)
    weather_add = float(weather["surge_adjustment"]) if weather else 0.0
    weather_label = weather["condition"] if weather else "Not checked"

    if override is not None:
        final_surge = max(1.0, min(5.0, float(override)))
        source = "user_override"
    else:
        final_surge = round(min(2.5, tod_mult + weather_add), 2)
        source = "time_and_weather_model"

    return {
        "multiplier": final_surge,
        "hour_local": hour,
        "timezone": TIMEZONE_NAME,
        "is_weekend": is_weekend,
        "time_of_day_multiplier": tod_mult,
        "time_of_day_label": tod_label,
        "weather_surge_add": weather_add,
        "weather_condition": weather_label,
        "source": source,
    }


def _round_to_5(amount: float) -> int:
    return int(round(amount / 5.0) * 5)


def _estimate_tier_fare(
    tier_key: str,
    distance_km: float,
    duration_min: float,
    surge_multiplier: float,
    city_multiplier: float,
    weather_eta_factor: float,
    enclosed_advice_needed: bool,
) -> dict[str, Any]:
    tier = RIDE_TIERS[tier_key]
    adjusted_duration_min = max(
        1.0,
        (duration_min / tier["speed_multiplier"]) * weather_eta_factor,
    )
    pickup_eta_min = max(1, round(tier["avg_pickup_eta_min"] * weather_eta_factor))

    base = tier["base_fare"]
    distance_cost = distance_km * tier["per_km"]
    time_cost = adjusted_duration_min * tier["per_min"]
    subtotal = max(tier["min_fare"], base + distance_cost + time_cost)
    city_adjusted = subtotal * city_multiplier
    estimated = city_adjusted * surge_multiplier

    low_est = _round_to_5(max(tier["min_fare"], estimated * 0.90))
    high_est = _round_to_5(estimated * 1.15)
    est_rounded = _round_to_5(estimated)
    if high_est <= low_est:
        high_est = low_est + 10

    weather_note = None
    if enclosed_advice_needed and not tier["enclosed"]:
        weather_note = "Exposed ride — consider Uber Go, Premier, or XL due to current weather."

    return {
        "vehicle_type": tier_key,
        "display_name": tier["display_name"],
        "capacity": tier["capacity"],
        "enclosed": tier["enclosed"],
        "currency": "INR",
        "estimated_inr": est_rounded,
        "min_inr": low_est,
        "max_inr": high_est,
        "estimate_display": f"₹{low_est}–₹{high_est}",
        "pickup_eta_min": pickup_eta_min,
        "trip_duration_min": round(adjusted_duration_min, 1),
        "surge_multiplier": surge_multiplier,
        "fare_breakdown": {
            "base_fare_inr": round(base, 2),
            "distance_fare_inr": round(distance_cost, 2),
            "time_fare_inr": round(time_cost, 2),
            "city_multiplier": city_multiplier,
            "pre_surge_inr": round(city_adjusted, 2),
            "surge_multiplier": surge_multiplier,
        },
        "weather_note": weather_note,
        "description": tier["description"],
    }


async def _try_uber_api_estimates(
    pickup: dict[str, Any],
    dropoff: dict[str, Any],
    client: httpx.AsyncClient,
) -> list[dict[str, Any]] | None:
    """Optionally query Uber Price Estimates API when UBER_SERVER_TOKEN is configured."""
    if not UBER_SERVER_TOKEN:
        return None

    headers = {
        "Authorization": f"Token {UBER_SERVER_TOKEN}",
        "Accept-Language": "en_IN",
    }
    params = {
        "start_latitude": pickup["lat"],
        "start_longitude": pickup["lon"],
        "end_latitude": dropoff["lat"],
        "end_longitude": dropoff["lon"],
    }
    try:
        resp = await client.get(UBER_PRICE_ESTIMATES_URL, params=params, headers=headers)
        resp.raise_for_status()
        prices = resp.json().get("prices") or []
        if not prices:
            return None
        formatted: list[dict[str, Any]] = []
        for item in prices:
            low = item.get("low_estimate")
            high = item.get("high_estimate")
            est = None
            if low is not None and high is not None:
                est = round((float(low) + float(high)) / 2)
            formatted.append(
                {
                    "vehicle_type": (item.get("display_name") or "").lower().replace(" ", "_"),
                    "display_name": item.get("display_name"),
                    "currency": item.get("currency_code", "INR"),
                    "estimated_inr": est,
                    "min_inr": low,
                    "max_inr": high,
                    "estimate_display": item.get("estimate"),
                    "trip_duration_min": round(float(item.get("duration", 0)) / 60.0, 1),
                    "distance_miles": item.get("distance"),
                    "surge_multiplier": float(item.get("surge_multiplier", 1.0) or 1.0),
                    "source": "uber_api",
                }
            )
        return formatted
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        logger.warning("Uber API request failed; falling back to local estimator: %s", exc)
        return None


def _summarize_weather_brief(weather: dict[str, Any] | None) -> dict[str, Any] | None:
    if not weather:
        return None
    return {k: v for k, v in weather.items() if k != "hourly"}


def _build_uber_deeplinks(
    pickup_lat: float,
    pickup_lon: float,
    pickup_name: str,
    dropoff_lat: float,
    dropoff_lon: float,
    dropoff_name: str,
) -> dict[str, str]:
    """Build Uber universal web and native app deep links with pre-filled pickup/dropoff pins."""
    params = urlencode(
        {
            "action": "setPickup",
            "pickup[latitude]": f"{pickup_lat:.6f}",
            "pickup[longitude]": f"{pickup_lon:.6f}",
            "pickup[nickname]": pickup_name,
            "pickup[formatted_address]": pickup_name,
            "dropoff[latitude]": f"{dropoff_lat:.6f}",
            "dropoff[longitude]": f"{dropoff_lon:.6f}",
            "dropoff[nickname]": dropoff_name,
            "dropoff[formatted_address]": dropoff_name,
        },
        quote_via=quote,
    )
    return {
        "universal_url": f"https://m.uber.com/ul/?{params}",
        "app_url": f"uber://riderequest?{params}",
    }


# ---------------------------------------------------------------------------
# MCP Server & Tools
# ---------------------------------------------------------------------------

mcp = MCPServer(
    name="uber-fare-mcp",
    instructions=(
        "Estimate Uber fares in India (INR) across Moto, Auto, Go, Premier, and XL. "
        "Supports place names (geocoded via OpenStreetMap), driving routes (OSRM), "
        "time-of-day surge, live Open-Meteo weather with rain/fog/heat surge & ETA impact, "
        "and optional live Uber API estimates when UBER_SERVER_TOKEN is set."
    ),
    version="1.0.0",
)


@mcp.tool()
async def estimate_uber_fare(
    pickup: str,
    dropoff: str,
    vehicle_type: Literal["all", "moto", "auto", "go", "premier", "xl"] = "all",
    departure_hour: int | None = None,
    surge_multiplier: float | None = None,
    include_weather: bool = True,
    country_code: str = DEFAULT_COUNTRY,
) -> dict[str, Any]:
    """Estimate Uber fare (INR), trip duration, surge, and weather impact between two locations.

    Args:
        pickup: Pickup place name/address (e.g. "Indiranagar, Bengaluru") or "lat, lng".
        dropoff: Dropoff place name/address (e.g. "Kempegowda International Airport") or "lat, lng".
        vehicle_type: Specific Uber tier ("moto", "auto", "go", "premier", "xl") or "all".
        departure_hour: Optional departure hour (0-23 in local timezone, default Asia/Kolkata).
        surge_multiplier: Optional manual surge override (1.0-5.0).
        include_weather: Fetch live weather at pickup and factor rain/fog/heat into surge & ETA.
        country_code: ISO 3166-1 alpha-2 country bias for geocoding (default "in").
    """
    if departure_hour is not None and not (0 <= departure_hour <= 23):
        return {"error": "departure_hour must be between 0 and 23."}
    if surge_multiplier is not None and not (1.0 <= surge_multiplier <= 5.0):
        return {"error": "surge_multiplier must be between 1.0 and 5.0."}

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        try:
            pickup_loc = await _resolve_location(pickup, client, country_code)
            dropoff_loc = await _resolve_location(dropoff, client, country_code)
        except ValueError as exc:
            return {"error": str(exc)}

        route = await _get_route(pickup_loc, dropoff_loc, client)

        weather: dict[str, Any] | None = None
        weather_error: str | None = None
        if include_weather:
            try:
                weather = await _fetch_weather(pickup_loc["lat"], pickup_loc["lon"], client)
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                weather_error = str(exc)
                logger.warning("Weather lookup failed: %s", exc)

        # Prefer live Uber API if configured and caller did not request a manual override
        live_estimates = None
        if UBER_SERVER_TOKEN and surge_multiplier is None and departure_hour is None:
            live_estimates = await _try_uber_api_estimates(pickup_loc, dropoff_loc, client)

    now_local = datetime.now(LOCAL_TZ)
    is_weekend = now_local.weekday() >= 5
    city_name, city_multiplier = _detect_city_multiplier(pickup_loc["display_name"])

    surge = _compute_surge(
        departure_hour=departure_hour,
        is_weekend=is_weekend,
        weather=weather,
        override=surge_multiplier,
    )

    deep_links = _build_uber_deeplinks(
        pickup_lat=pickup_loc["lat"],
        pickup_lon=pickup_loc["lon"],
        pickup_name=pickup_loc.get("display_name") or pickup,
        dropoff_lat=dropoff_loc["lat"],
        dropoff_lon=dropoff_loc["lon"],
        dropoff_name=dropoff_loc.get("display_name") or dropoff,
    )

    if live_estimates is not None:
        filtered = (
            live_estimates
            if vehicle_type == "all"
            else [e for e in live_estimates if vehicle_type in (e.get("vehicle_type") or "")]
        )
        return {
            "source": "uber_api",
            "currency": "INR",
            "city": city_name,
            "pickup": pickup_loc,
            "dropoff": dropoff_loc,
            "route": route,
            "deep_links": deep_links,
            "weather": _summarize_weather_brief(weather),
            "weather_error": weather_error,
            "estimates": filtered or live_estimates,
        }

    weather_eta_factor = float(weather["eta_factor"]) if weather else 1.0
    enclosed_needed = bool(
        weather and weather["category"] in {"light_rain", "moderate_rain", "heavy_rain", "thunderstorm", "heat"}
    )

    tier_keys = list(RIDE_TIERS.keys()) if vehicle_type == "all" else [vehicle_type]
    estimates = [
        _estimate_tier_fare(
            key,
            distance_km=route["distance_km"],
            duration_min=route["duration_min"],
            surge_multiplier=surge["multiplier"],
            city_multiplier=city_multiplier,
            weather_eta_factor=weather_eta_factor,
            enclosed_advice_needed=enclosed_needed,
        )
        for key in tier_keys
    ]

    cheapest = min(estimates, key=lambda e: e["estimated_inr"])
    fastest = min(estimates, key=lambda e: e["pickup_eta_min"] + e["trip_duration_min"])
    weather_safe_options = [e for e in estimates if e["enclosed"]]
    best_weather_pick = min(weather_safe_options, key=lambda e: e["estimated_inr"]) if weather_safe_options else cheapest

    return {
        "source": "estimator",
        "note": (
            "Estimated INR fares using distance/time pricing, IST demand curve, and live weather. "
            "Set UBER_SERVER_TOKEN to query live Uber API estimates when available."
        ),
        "currency": "INR",
        "city": city_name or "India (default rates)",
        "city_multiplier": city_multiplier,
        "pickup": pickup_loc,
        "dropoff": dropoff_loc,
        "route": route,
        "deep_links": deep_links,
        "surge": surge,
        "weather": _summarize_weather_brief(weather),
        "weather_error": weather_error,
        "recommendations": {
            "cheapest": cheapest["display_name"],
            "fastest": fastest["display_name"],
            "weather_recommended": best_weather_pick["display_name"] if enclosed_needed else cheapest["display_name"],
        },
        "estimates": estimates,
    }


@mcp.tool()
async def compare_ride_options(
    pickup: str,
    dropoff: str,
    sort_by: Literal["price", "eta", "capacity"] = "price",
    passengers: int = 1,
    departure_hour: int | None = None,
    include_weather: bool = True,
    country_code: str = DEFAULT_COUNTRY,
) -> dict[str, Any]:
    """Compare and rank Uber India ride tiers filtered by passenger count.

    Args:
        pickup: Pickup place name or "lat, lng".
        dropoff: Dropoff place name or "lat, lng".
        sort_by: Sort results by "price", "eta" (total pickup + trip), or "capacity".
        passengers: Minimum passenger capacity required (1-6).
        departure_hour: Optional departure hour (0-23 in local timezone).
        include_weather: Include live weather impact and enclosed-cab guidance.
        country_code: ISO 3166-1 alpha-2 country bias for geocoding (default "in").
    """
    if not (1 <= passengers <= 6):
        return {"error": "passengers must be between 1 and 6."}

    result = await estimate_uber_fare(
        pickup=pickup,
        dropoff=dropoff,
        vehicle_type="all",
        departure_hour=departure_hour,
        include_weather=include_weather,
        country_code=country_code,
    )
    if "error" in result:
        return result

    options = [
        e for e in result["estimates"] if e.get("capacity", 4) >= passengers
    ]
    if sort_by == "price":
        options.sort(key=lambda e: e.get("estimated_inr") or 0)
    elif sort_by == "eta":
        options.sort(
            key=lambda e: (e.get("pickup_eta_min", 5) + e.get("trip_duration_min", 0))
        )
    else:
        options.sort(key=lambda e: (e.get("capacity", 4), e.get("estimated_inr") or 0))

    return {
        "source": result["source"],
        "currency": result["currency"],
        "city": result.get("city"),
        "route": result["route"],
        "deep_links": result.get("deep_links"),
        "surge": result.get("surge"),
        "weather": result.get("weather"),
        "filter": {"passengers": passengers, "sort_by": sort_by},
        "ranked_options": options,
    }


@mcp.tool()
async def get_weather_for_location(
    location: str,
    country_code: str = DEFAULT_COUNTRY,
) -> dict[str, Any]:
    """Get live weather and estimated Uber surge/ETA impact for a location.

    Args:
        location: Place name/address (e.g. "Bandra, Mumbai") or "lat, lng".
        country_code: ISO 3166-1 alpha-2 country bias for geocoding (default "in").
    """
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        try:
            loc = await _resolve_location(location, client, country_code)
            weather = await _fetch_weather(loc["lat"], loc["lon"], client)
        except ValueError as exc:
            return {"error": str(exc)}
        except (httpx.HTTPError, KeyError) as exc:
            return {"error": f"Weather service error: {exc}"}

    return {
        "location": loc,
        "weather": _summarize_weather_brief(weather),
    }


@mcp.tool()
async def estimate_surge_windows(
    pickup: str,
    day_type: Literal["today", "weekday", "weekend"] = "today",
    include_weather: bool = True,
    hours_ahead: int = 12,
    country_code: str = DEFAULT_COUNTRY,
) -> dict[str, Any]:
    """Forecast upcoming hourly surge multipliers combining time-of-day and weather forecast.

    Args:
        pickup: Pickup place name or "lat, lng".
        day_type: "today" (uses current day), "weekday", or "weekend".
        include_weather: Factor Open-Meteo hourly precipitation/weather forecast into each hour.
        hours_ahead: Number of upcoming hours to project (1-24, default 12).
        country_code: ISO 3166-1 alpha-2 country bias for geocoding (default "in").
    """
    hours_ahead = max(1, min(24, hours_ahead))
    now_local = datetime.now(LOCAL_TZ)

    hourly_map: dict[str, dict[str, Any]] = {}
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        try:
            loc = await _resolve_location(pickup, client, country_code)
        except ValueError as exc:
            return {"error": str(exc)}

        if include_weather:
            try:
                weather = await _fetch_weather(
                    loc["lat"], loc["lon"], client, include_hourly=True
                )
                hourly = weather.get("hourly") or {}
                times = hourly.get("time") or []
                codes = hourly.get("weather_code") or []
                precips = hourly.get("precipitation") or []
                probs = hourly.get("precipitation_probability") or []
                winds = hourly.get("wind_speed_10m") or []
                temps = hourly.get("temperature_2m") or []
                for idx, ts in enumerate(times):
                    hourly_map[ts] = {
                        "weather_code": int(codes[idx]) if idx < len(codes) and codes[idx] is not None else 0,
                        "precipitation_mm": float(precips[idx]) if idx < len(precips) and precips[idx] is not None else 0.0,
                        "precipitation_probability_pct": probs[idx] if idx < len(probs) else None,
                        "wind_speed_kmh": float(winds[idx]) if idx < len(winds) and winds[idx] is not None else 0.0,
                        "temperature_c": float(temps[idx]) if idx < len(temps) and temps[idx] is not None else None,
                    }
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                logger.warning("Hourly weather forecast failed: %s", exc)

    windows: list[dict[str, Any]] = []
    for offset in range(hours_ahead):
        dt = now_local + timedelta(hours=offset)
        slot_key = dt.strftime("%Y-%m-%dT%H:00")
        if day_type == "weekday":
            is_weekend = False
        elif day_type == "weekend":
            is_weekend = True
        else:
            is_weekend = dt.weekday() >= 5

        tod_mult, tod_label = _time_of_day_surge(dt.hour, is_weekend)
        weather_add = 0.0
        condition = None
        precip_prob = None
        if slot_key in hourly_map:
            hw = hourly_map[slot_key]
            condition, _, impact = _classify_weather_impact(
                hw["weather_code"],
                hw["precipitation_mm"],
                hw["wind_speed_kmh"],
                hw["temperature_c"],
            )
            weather_add = float(impact["surge_add"])
            precip_prob = hw["precipitation_probability_pct"]

        total_surge = round(min(2.5, tod_mult + weather_add), 2)
        windows.append(
            {
                "time_local": dt.strftime("%Y-%m-%d %H:00"),
                "hour": dt.hour,
                "estimated_surge": total_surge,
                "time_of_day_label": tod_label,
                "time_of_day_multiplier": tod_mult,
                "weather_condition": condition,
                "precipitation_probability_pct": precip_prob,
                "weather_surge_add": weather_add,
            }
        )

    best_window = min(windows, key=lambda w: w["estimated_surge"])
    peak_window = max(windows, key=lambda w: w["estimated_surge"])

    return {
        "location": loc,
        "timezone": TIMEZONE_NAME,
        "day_type": day_type,
        "best_time_to_ride": best_window,
        "highest_surge_window": peak_window,
        "windows": windows,
    }


@mcp.tool()
def get_fare_rates() -> dict[str, Any]:
    """Return the configured India (INR) ride tier rates, city multipliers, and active mode."""
    return {
        "currency": "INR",
        "timezone": TIMEZONE_NAME,
        "default_country": DEFAULT_COUNTRY,
        "live_uber_api_configured": bool(UBER_SERVER_TOKEN),
        "auth_enabled": bool(MCP_API_KEY),
        "weather_provider": "Open-Meteo (free, no API key)",
        "geocoding_provider": "OpenStreetMap Nominatim (free, no API key)",
        "routing_provider": "OSRM driving API with Haversine fallback",
        "ride_tiers": RIDE_TIERS,
        "city_multipliers": CITY_MULTIPLIERS,
    }


# ---------------------------------------------------------------------------
# ASGI App, Bearer Auth Middleware & Health Check (Render-ready)
# ---------------------------------------------------------------------------


def _build_transport_security() -> TransportSecuritySettings:
    """Allow localhost and Render hostnames without failing DNS rebinding checks."""
    allowed_hosts = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]:*"]
    allowed_origins = [
        "http://localhost",
        "http://localhost:*",
        "http://127.0.0.1",
        "http://127.0.0.1:*",
    ]

    render_host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if render_host:
        allowed_hosts.extend([render_host, f"{render_host}:*"])
        allowed_origins.append(f"https://{render_host}")

    extra_hosts = os.getenv("ALLOWED_HOSTS", "").strip()
    if extra_hosts:
        for h in extra_hosts.split(","):
            host = h.strip()
            if host and host not in allowed_hosts:
                allowed_hosts.append(host)

    extra_origins = os.getenv("ALLOWED_ORIGINS", "").strip()
    if extra_origins:
        for o in extra_origins.split(","):
            origin = o.strip()
            if origin and origin not in allowed_origins:
                allowed_origins.append(origin)

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


class BearerAuthMiddleware:
    """Pure ASGI Bearer token middleware protecting /mcp without breaking streaming."""

    def __init__(self, app: Any, api_key: str) -> None:
        self._app = app
        self._api_key = api_key

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path in {"/", "/health"} or not self._api_key:
            await self._app(scope, receive, send)
            return

        if path == "/mcp" or path.startswith("/mcp/"):
            headers = dict(scope.get("headers") or [])
            auth_header = headers.get(b"authorization", b"").decode("latin-1").strip()
            scheme, _, token = auth_header.partition(" ")
            valid = (
                scheme.lower() == "bearer"
                and bool(token)
                and hmac.compare_digest(token.strip(), self._api_key)
            )
            if not valid:
                response = JSONResponse(
                    {"error": "Unauthorized. Provide header: Authorization: Bearer <MCP_API_KEY>"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return

        await self._app(scope, receive, send)


async def health_check(_request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "status": "ok",
            "service": "uber-fare-mcp",
            "currency": "INR",
            "uber_api_configured": bool(UBER_SERVER_TOKEN),
            "auth_enabled": bool(MCP_API_KEY),
            "mcp_endpoint": "/mcp",
        }
    )


async def root_info(_request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "name": "uber-fare-mcp",
            "description": "India (INR) Uber Fare Estimator MCP server with weather-aware surge & ETA",
            "transport": "streamable-http",
            "mcp_endpoint": "/mcp",
            "health_endpoint": "/health",
            "auth_required": bool(MCP_API_KEY),
            "tools": [
                "estimate_uber_fare",
                "compare_ride_options",
                "get_weather_for_location",
                "estimate_surge_windows",
                "get_fare_rates",
            ],
        }
    )


def create_app() -> Any:
    if REQUIRE_AUTH and not MCP_API_KEY:
        raise RuntimeError("REQUIRE_AUTH is enabled but MCP_API_KEY is not set.")
    if not MCP_API_KEY:
        logger.warning(
            "MCP_API_KEY is not set; /mcp is unauthenticated. Set MCP_API_KEY before exposing publicly."
        )

    starlette_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=_build_transport_security(),
        host="0.0.0.0",
    )
    starlette_app.routes.append(Route("/health", health_check, methods=["GET"]))
    starlette_app.routes.append(Route("/", root_info, methods=["GET"]))
    return BearerAuthMiddleware(starlette_app, MCP_API_KEY)


app = create_app()


if __name__ == "__main__":
    if "--stdio" in sys.argv:
        mcp.run(transport="stdio")
    else:
        import uvicorn

        port = int(os.getenv("PORT", "8000"))
        uvicorn.run(app, host="0.0.0.0", port=port)
