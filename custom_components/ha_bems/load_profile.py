"""Local 15-minute estimates of non-flexible consumption from annual kWh."""

from datetime import UTC, datetime, timedelta
from functools import lru_cache
import json
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo

import holidays

STEP = timedelta(minutes=15)
STANDARD_PROFILES = ("H0", "H25", "G25")
COMBINED_PROFILE = "constant_base"


def load_settings(config: dict):
    """Validate legacy and combined settings without changing saved identities."""
    annual = float(config["annual_consumption_kwh"])
    if not isfinite(annual) or annual < 0:
        raise ValueError("Annual consumption must be finite and nonnegative")
    profile = config["load_profile"]
    if profile == COMBINED_PROFILE:
        profile = config["standard_load_profile"]
        if profile not in STANDARD_PROFILES:
            raise ValueError("Choose H0, H25 or G25 for the standard component")
        share = float(config["constant_load_percent"])
        if not isfinite(share) or not 0 <= share <= 100:
            raise ValueError("Constant load share must be between 0 and 100 percent")
        return annual, profile, share / 100
    if profile not in (*STANDARD_PROFILES, "constant"):
        raise ValueError("Unknown load profile")
    return annual, profile, 0.0


@lru_cache(maxsize=1)
def _tables():
    return json.loads((Path(__file__).parent / "data/load_profiles.json").read_text(encoding="utf-8"))["profiles"]


@lru_cache(maxsize=12)
def year_shape(year: int, timezone: str, profile: str, country: str, subdivision: str):
    """Return UTC-aligned slots; normalise across actual local-year duration.

    Compute off the HA event loop. UTC stepping explicitly preserves both
    autumn repeated hours and omits nonexistent spring hours.
    """
    if profile not in ("H0", "H25", "G25", "constant"):
        raise ValueError("Unknown load profile")
    tz = ZoneInfo(timezone)
    first = datetime(year, 1, 1, tzinfo=tz).astimezone(UTC)
    end = datetime(year + 1, 1, 1, tzinfo=tz).astimezone(UTC)
    calendar = holidays.country_holidays(country, subdiv=subdivision or None, years=year) if country else {}
    tables = _tables() if profile != "constant" else None
    weights = []
    cursor = first
    while cursor < end:
        local = cursor.astimezone(tz)
        if profile == "constant":
            value = 1.0
        else:
            date = local.date()
            if date.weekday() == 6 or date in calendar:
                day = "sunday"
            elif date.weekday() == 5 or (date.month == 12 and date.day in (24, 31)):
                day = "saturday"
            else:
                day = "workday"
            if profile in ("H25", "G25"):
                period = str(date.month)
            elif (5, 15) <= (date.month, date.day) <= (9, 14):
                period = "summer"
            elif (date.month, date.day) >= (11, 1) or (date.month, date.day) <= (3, 20):
                period = "winter"
            else:
                period = "transition"
            day_number = date.timetuple().tm_yday
            # BDEW's commercial G25 table must not use household dynamisation.
            dynamic = 1.0 if profile == "G25" else (
                -3.92e-10 * day_number**4 + 3.2e-7 * day_number**3
                - 7.02e-5 * day_number**2 + 2.1e-3 * day_number + 1.24)
            value = tables[profile][period][day][local.hour * 4 + local.minute // 15] * dynamic
        weights.append(value)
        cursor += STEP
    # A sum of normalised slot energies of 1.0 represents the annual total.
    total = sum(weights)
    return first, tuple(value / total for value in weights)


def load_forecast(config: dict, now: datetime, timezone: str, hours=72) -> list[dict]:
    annual, profile, constant_share = load_settings(config)
    tz = ZoneInfo(timezone)
    cursor = now.astimezone(UTC).replace(second=0, microsecond=0)
    cursor -= timedelta(minutes=cursor.minute % 15)
    records = []
    # Include the partly elapsed current quarter plus a full 72 hours ahead.
    for _ in range(hours * 4 + 1):
        year = cursor.astimezone(tz).year
        first, weights = year_shape(year, timezone, profile,
                                    config.get("holiday_country", "AT"),
                                    config.get("holiday_subdivision", ""))
        weight = weights[int((cursor - first) / STEP)]
        # Shares refer to annual energy, not an added fixed power. Both parts
        # therefore retain the total over leap years and daylight-saving time.
        if constant_share:
            weight = constant_share / len(weights) + (1 - constant_share) * weight
        energy = weight * annual
        records.append({
            "start": cursor.isoformat(), "end": (cursor + STEP).isoformat(),
            "power_w": round(energy * 4000, 6), "energy_kwh": round(energy, 9),
        })
        cursor += STEP
    return records
