"""Diagnostics support for PSE&G Energy.

Lets users download a debug file from the integration page to attach to an issue.
Cookies, passwords, MFA codes, usernames and the meter name are never included.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_AUTH_SERVER_URL,
    CONF_COOKIE,
    CONF_ELECTRIC_METER_NEXT_SLOT,
    CONF_ELECTRIC_METER_SLOTS,
    CONF_GAS_METER_HISTORY_END,
    CONF_GAS_METER_NEXT_SLOT,
    CONF_GAS_METER_SLOTS,
    CONF_MFA_CODE,
    CONF_PASSWORD,
    CONF_USERNAME,
    DOMAIN,
    SUBENTRY_TYPE_ELECTRIC_METER,
    SUBENTRY_TYPE_GAS_METER,
)
from .coordinator import keep_alive_enabled

TO_REDACT = {
    CONF_COOKIE,
    CONF_PASSWORD,
    CONF_MFA_CODE,
    CONF_USERNAME,
    # Slot and cutoff map keys are internal_ids
    CONF_ELECTRIC_METER_SLOTS,
    CONF_GAS_METER_SLOTS,
    CONF_GAS_METER_HISTORY_END,
    # Poll data: the meter name from the portal is account data
    "meter",
    "meter_number",
    "internal_id",
}


def _auth_server_host(url: Any) -> Any:
    """Keep only scheme, host and port of the add-on URL, never credentials or a path."""
    if not url or not isinstance(url, str):
        return url
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname
        port = parts.port
    except ValueError:
        return REDACTED
    if not parts.scheme or not host:
        return REDACTED
    # An unencoded "?", "#" or "/" in a password ends the host part early, so the
    # parsed host would be the username or part of the password
    if "@" in url and "@" not in parts.netloc:
        return REDACTED
    return f"{parts.scheme}://{host}:{port}" if port else f"{parts.scheme}://{host}"


def _cookie_names(cookie: Any) -> list[str]:
    """Names of the stored cookies, so a missing session cookie shows. Never values."""
    if not cookie or not isinstance(cookie, str):
        return []
    names = set()
    for part in cookie.split(";"):
        name, sep, _ = part.partition("=")
        name = name.strip()
        if sep and name:
            names.add(name)
    return sorted(names)


def _redact_title(title: str, entry: ConfigEntry) -> str:
    """Entry titles look like "PSE&G (<username>)"."""
    username = entry.data.get(CONF_USERNAME)
    if title and username and str(username).lower() in title.lower():
        return REDACTED
    return title


def _summarize_gas_records(records: Any) -> dict[str, Any] | None:
    """Summarize gas billing records without meter names or IDs."""
    if not isinstance(records, list):
        return None
    latest = max(
        records,
        key=lambda record: _date_string(record.get("start")) or "",
        default=None,
    )
    return {
        "record_count": len(records),
        "latest_period": (
            {
                "start": _date_string(latest.get("start")),
                "end": _date_string(latest.get("end")),
            }
            if latest
            else None
        ),
    }


def _summarize_data(data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Poll data with the meter name redacted and the hourly series reduced to a count."""
    if data is None:
        return None
    raw = dict(data)
    # Remove maps keyed by raw series names (meter numbers) or internal_ids
    raw.pop("meter_series_data", None)
    raw.pop("meters", None)
    raw.pop("gas_meters", None)
    summary = async_redact_data(raw, TO_REDACT)
    hourly = summary.pop("hourly_records", None)
    summary["hourly_record_count"] = len(hourly) if isinstance(hourly, list) else None
    gas = summary.pop("gas", None)
    if (gas_summary := _summarize_gas_records(gas)) is not None:
        summary["gas_summary"] = gas_summary
    return summary


def _date_string(value: Any) -> str | None:
    """Return a date or datetime as an ISO string."""
    return value.isoformat() if hasattr(value, "isoformat") else None


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    data = async_redact_data(dict(entry.data), TO_REDACT)
    if CONF_AUTH_SERVER_URL in data:
        data[CONF_AUTH_SERVER_URL] = _auth_server_host(data[CONF_AUTH_SERVER_URL])

    diagnostics: dict[str, Any] = {
        "entry": {
            "title": _redact_title(entry.title, entry),
            # The unique_id is the username for entries created with a sign-in
            "unique_id": REDACTED if entry.unique_id else None,
            "version": entry.version,
            "data": data,
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "keep_alive_enabled": keep_alive_enabled(entry.data, entry.options),
        "coordinator": None,
    }

    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)

    raw_subentries = getattr(entry, "subentries", None)
    electric_subs = sorted(
        (
            sub
            for sub in (
                raw_subentries.values() if isinstance(raw_subentries, Mapping) else ()
            )
            if getattr(sub, "subentry_type", None) == SUBENTRY_TYPE_ELECTRIC_METER
        ),
        key=lambda sub: int(sub.data.get("slot", 0)),
    )
    match_status = (
        getattr(coordinator, "subentry_match_status", {})
        if coordinator is not None
        else {}
    )
    diagnostics["electric_meters"] = {
        "count": len(electric_subs),
        "migrated": CONF_ELECTRIC_METER_SLOTS in entry.data,
        "next_slot": entry.data.get(CONF_ELECTRIC_METER_NEXT_SLOT),
        "subentries": [
            {
                "slot": sub.data.get("slot"),
                "matched": match_status.get(sub.subentry_id),
            }
            for sub in electric_subs
        ],
    }

    gas_subs = sorted(
        (
            sub
            for sub in (
                raw_subentries.values() if isinstance(raw_subentries, Mapping) else ()
            )
            if getattr(sub, "subentry_type", None) == SUBENTRY_TYPE_GAS_METER
        ),
        key=lambda sub: int(sub.data.get("slot", 0)),
    )
    gas_match_status = (
        getattr(coordinator, "gas_subentry_match_status", {})
        if coordinator is not None
        else {}
    )
    gas_meters_data: Mapping[str, Any] = {}
    if coordinator is not None:
        if isinstance(coordinator.data, Mapping) and isinstance(
            coordinator.data.get("gas_meters"), Mapping
        ):
            gas_meters_data = coordinator.data["gas_meters"]
        elif isinstance(getattr(coordinator, "_gas_meters_data", None), Mapping):
            gas_meters_data = coordinator._gas_meters_data

    def _gas_subentry_diag(sub: Any) -> dict[str, Any]:
        summary = _summarize_gas_records(
            gas_meters_data.get(sub.data.get("internal_id"))
        ) or {"record_count": 0, "latest_period": None}
        return {
            "slot": sub.data.get("slot"),
            "matched": gas_match_status.get(sub.subentry_id),
            **summary,
        }

    diagnostics["gas_meters"] = {
        "count": len(gas_subs),
        "migrated": CONF_GAS_METER_SLOTS in entry.data,
        "next_slot": entry.data.get(CONF_GAS_METER_NEXT_SLOT),
        "subentries": [_gas_subentry_diag(sub) for sub in gas_subs],
    }

    if coordinator is None:
        return diagnostics

    next_update = coordinator.next_update_time
    diagnostics["coordinator"] = {
        "status": coordinator.status,
        "auth_required": coordinator.auth_required,
        "last_update_success": getattr(coordinator, "last_update_success", None),
        "last_successful_update": coordinator.last_successful_update,
        "next_update_time": next_update.isoformat() if next_update else None,
        "effective_rate": coordinator.effective_rate,
        "rate_source": coordinator.rate_source,
        "days_used_for_rate": coordinator.days_used_for_rate,
        "gas_rate": coordinator.gas_rate,
        "gas_monthly_charge": coordinator.gas_monthly_charge,
        "has_cookie": bool(coordinator.client.cookie),
        "cookie_names": _cookie_names(coordinator.client.cookie),
        "services": async_redact_data(coordinator.discovered_services, TO_REDACT),
        "data": _summarize_data(coordinator.data),
    }
    return diagnostics
