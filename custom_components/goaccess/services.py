"""Domain service handlers for GoAccess."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .api import GoAccessApiError
from .const import DOMAIN
from .coordinator import GoAccessCoordinator
from .models import get_zoneinfo, parse_datetime, visitor_public_pass_url


def _get_coordinator(hass: HomeAssistant, entry_id: str | None = None) -> GoAccessCoordinator:
    entries = hass.config_entries.async_entries(DOMAIN)
    loaded = [e for e in entries if e.state == ConfigEntryState.LOADED]
    if not loaded:
        raise HomeAssistantError("No loaded GoAccess integration entry found")
    if entry_id:
        for entry in loaded:
            if entry.entry_id == entry_id:
                return entry.runtime_data
        raise HomeAssistantError(f"GoAccess config entry '{entry_id}' not found or not loaded")
    return loaded[0].runtime_data


def _resolve_household_id(coordinator: GoAccessCoordinator, household_id: str | None) -> str:
    households = coordinator.data.households
    if household_id:
        hid = str(household_id)
        if hid in households:
            return hid
        raise HomeAssistantError(f"Household '{hid}' is not configured in this GoAccess entry")
    if len(households) == 1:
        return next(iter(households))
    if not households:
        raise HomeAssistantError("No households available on this GoAccess account")
    raise HomeAssistantError(
        "Multiple households exist on this account; please specify 'household_id'"
    )


def _to_iso_in_tz(value: Any, tz_name: str) -> str:
    tz = get_zoneinfo(tz_name)
    dt = parse_datetime(value, tz)
    if dt is None:
        raise HomeAssistantError(f"Invalid date/datetime value: {value}")
    return dt.astimezone(tz).isoformat()


async def async_register_services(hass: HomeAssistant) -> None:
    """Register all GoAccess services once."""
    if hass.services.has_service(DOMAIN, "open_gate"):
        return

    async def handle_open_gate(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        control_id = call.data.get("control_id")
        name = call.data.get("name")
        controls = coord.data.openable_controls
        target = controls.get(str(control_id)) if control_id else None
        if target is None and name:
            needle = str(name).strip().lower()
            target = next(
                (c for c in controls.values() if c.name.lower() == needle),
                None,
            )
        if target is None:
            raise HomeAssistantError(
                "Gate/amenity control not found. Provide a valid 'control_id' or 'name'."
            )
        cid = coord.data.community_id
        try:
            if target.kind == "2n":
                res = await coord.client.async_open_resident_gate(
                    target.target_id, community_id=cid
                )
            elif target.kind == "amenity":
                res = await coord.client.async_open_amenity(
                    target.target_id, community_id=cid
                )
            else:
                res = await coord.client.async_open_pdk_device(
                    target.pdk_device_id or target.target_id,
                    target.name,
                    community_id=cid,
                )
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to open {target.name}: {err}") from err
        return {"control_id": target.control_id, "name": target.name, "result": res}

    async def handle_add_visitor(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        hid = _resolve_household_id(coord, call.data.get("household_id"))
        tz_name = coord.data.timezone

        visitor_type_id = call.data.get("visitor_type_id")
        visitor_type_obj: dict[str, Any] | None = None
        if visitor_type_id:
            for vt in coord.data.visitor_types:
                if str(vt.get("id")) == str(visitor_type_id):
                    visitor_type_obj = vt
                    break
        elif coord.data.visitor_types:
            visitor_type_obj = coord.data.visitor_types[0]
            visitor_type_id = visitor_type_obj.get("id")

        validity = str(call.data.get("validity") or "Temporary")
        start_raw = call.data.get("start_date")
        end_raw = call.data.get("end_date")
        if validity == "Permanent":
            start_iso = None
            end_iso = None
        else:
            start_iso = _to_iso_in_tz(start_raw, tz_name) if start_raw else None
            end_iso = _to_iso_in_tz(end_raw, tz_name) if end_raw else None
            if validity == "Temporary" and (not start_iso or not end_iso):
                raise HomeAssistantError(
                    "Temporary visitors require both 'start_date' and 'end_date'"
                )

        payload: dict[str, Any] = {
            "household_id": hid,
            "name": str(call.data["name"]).strip(),
            "validity": validity,
            "start_date": start_iso,
            "end_date": end_iso,
            "weekdays": list(call.data.get("weekdays") or []),
            "photos": [],
            "visitor_profiles": [],
        }
        if visitor_type_id is not None:
            payload["visitor_type"] = visitor_type_id
        if visitor_type_obj and isinstance(visitor_type_obj.get("data"), dict):
            vtype_label = visitor_type_obj["data"].get("type")
            if vtype_label:
                payload["type"] = vtype_label
        if call.data.get("license_plate"):
            payload["license_plate"] = str(call.data["license_plate"]).strip().upper()
        if call.data.get("associated_plates"):
            payload["associated_plates"] = [
                str(p).strip().upper() for p in call.data["associated_plates"]
            ]
        for opt_key in ("notes", "email", "phone"):
            if call.data.get(opt_key) is not None:
                payload[opt_key] = call.data[opt_key]

        try:
            created = await coord.client.async_create_visitor(payload)
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to create visitor: {err}") from err
        await coord.async_force_full_refresh()
        vid = created.get("id") if isinstance(created, dict) else None
        return {
            "visitor": created,
            "pass_url": visitor_public_pass_url(vid) if vid is not None else None,
        }

    async def handle_update_visitor(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        visitor_id = str(call.data["visitor_id"])
        tz_name = coord.data.timezone
        payload: dict[str, Any] = {}
        for key in ("name", "notes", "archive"):
            if key in call.data:
                payload[key] = call.data[key]
        if "license_plate" in call.data:
            payload["license_plate"] = str(call.data["license_plate"]).strip().upper()
        if "weekdays" in call.data:
            payload["weekdays"] = list(call.data["weekdays"])
        if "start_date" in call.data:
            payload["start_date"] = _to_iso_in_tz(call.data["start_date"], tz_name)
        if "end_date" in call.data:
            payload["end_date"] = _to_iso_in_tz(call.data["end_date"], tz_name)
        if not payload:
            raise HomeAssistantError("No fields provided to update_visitor")
        try:
            res = await coord.client.async_update_visitor(visitor_id, payload)
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to update visitor {visitor_id}: {err}") from err
        await coord.async_force_full_refresh()
        return {"visitor_id": visitor_id, "result": res}

    async def handle_remove_visitor(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        visitor_id = str(call.data["visitor_id"])
        try:
            await coord.client.async_archive_visitor(visitor_id)
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to remove visitor {visitor_id}: {err}") from err
        await coord.async_force_full_refresh()

    async def handle_get_visitor_pass(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        visitor_id = str(call.data["visitor_id"])
        try:
            pub = await coord.client.async_get_visitor_public(visitor_id)
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to fetch visitor pass {visitor_id}: {err}") from err
        return {
            "visitor_id": visitor_id,
            "pass_url": visitor_public_pass_url(visitor_id),
            "visitor": pub,
        }

    async def handle_add_safelist(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        hid = _resolve_household_id(coord, call.data.get("household_id"))
        uid = coord.data.user.get("id")
        payload: dict[str, Any] = {
            "community_id": coord.data.community_id,
            "household_id": hid,
            "created_by": uid,
            "guest_name": str(call.data["guest_name"]).strip(),
            "date": _to_iso_in_tz(call.data["date"], coord.data.timezone),
        }
        for key in ("license_plate", "make", "model", "color"):
            if call.data.get(key):
                val = str(call.data[key]).strip()
                payload[key] = val.upper() if key == "license_plate" else val
        try:
            res = await coord.client.async_create_safelist(payload)
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to add safelist entry: {err}") from err
        await coord.async_force_full_refresh()
        return {"safelist": res}

    async def handle_add_household_event(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        hid = _resolve_household_id(coord, call.data.get("household_id"))
        tz_name = coord.data.timezone
        payload: dict[str, Any] = {
            "household_id": hid,
            "community_id": coord.data.community_id,
            "name": str(call.data["name"]).strip(),
            "start_date": _to_iso_in_tz(call.data["start_date"], tz_name),
            "end_date": _to_iso_in_tz(call.data["end_date"], tz_name),
        }
        if call.data.get("description"):
            payload["description"] = call.data["description"]
        if call.data.get("location"):
            payload["location"] = call.data["location"]
        try:
            res = await coord.client.async_create_household_event(payload)
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to create household event: {err}") from err
        await coord.async_force_full_refresh()
        return {"event": res}

    async def handle_upload_event_visitors(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        event_id = str(call.data["event_id"])
        visitors = list(call.data["visitors"])
        try:
            res = await coord.client.async_upload_event_visitors(event_id, visitors)
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to upload event visitors: {err}") from err
        await coord.async_force_full_refresh()
        return {"event_id": event_id, "result": res}

    async def handle_create_service_request(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        hid = _resolve_household_id(coord, call.data.get("household_id"))
        payload: dict[str, Any] = {
            "household_id": hid,
            "title": str(call.data["title"]).strip(),
            "description": str(call.data["description"]).strip(),
            "location": str(call.data.get("location") or "").strip(),
        }
        try:
            res = await coord.client.async_create_service_request(payload)
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to create service request: {err}") from err
        await coord.async_force_full_refresh()
        return {"service_request": res}

    async def handle_create_homewatch(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        hid = _resolve_household_id(coord, call.data.get("household_id"))
        tz_name = coord.data.timezone
        payload = {
            "start_date": _to_iso_in_tz(call.data["start_date"], tz_name),
            "end_date": _to_iso_in_tz(call.data["end_date"], tz_name),
            "notes": str(call.data["notes"]).strip(),
        }
        try:
            res = await coord.client.async_create_homewatch(
                coord.data.community_id, hid, payload
            )
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to create homewatch notice: {err}") from err
        await coord.async_force_full_refresh()
        return {"homewatch": res}

    async def handle_book_amenity(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        hid = _resolve_household_id(coord, call.data.get("household_id"))
        tz_name = coord.data.timezone
        payload: dict[str, Any] = {
            "community_id": coord.data.community_id,
            "household_id": hid,
            "amenity_id": call.data["amenity_id"],
            "start_time": _to_iso_in_tz(call.data["start_time"], tz_name),
            "end_time": _to_iso_in_tz(call.data["end_time"], tz_name),
        }
        if call.data.get("notes"):
            payload["notes"] = call.data["notes"]
        try:
            res = await coord.client.async_create_amenity_booking(payload)
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to book amenity: {err}") from err
        await coord.async_force_full_refresh()
        return {"booking": res}

    async def handle_get_access_logs(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        hid = _resolve_household_id(coord, call.data.get("household_id"))
        page = int(call.data.get("page", 1))
        limit = int(call.data.get("limit", 25))
        try:
            res = await coord.client.async_get_household_access_logs(
                hid,
                page=page,
                limit=limit,
                resident_endpoint=False,
            )
        except GoAccessApiError as err:
            raise HomeAssistantError(f"Failed to fetch access logs: {err}") from err
        return {
            "household_id": hid,
            "logs": res.get("data") or [],
            "total_items": res.get("total_items"),
        }

    async def handle_search_resident_directory(call: ServiceCall) -> ServiceResponse:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        query = str(call.data.get("query") or "").strip().lower()
        limit = int(call.data.get("limit", 25))
        try:
            residents = await coord.client.async_get_resident_directory(
                coord.data.community_id if coord.data else None
            )
        except GoAccessApiError as err:
            raise HomeAssistantError(
                f"Failed to fetch resident directory: {err}"
            ) from err

        if query:
            matches = [
                r
                for r in residents
                if any(
                    query in str(r.get(k) or "").lower()
                    for k in ("name", "address", "lot_number", "email", "phone")
                )
            ]
        else:
            matches = list(residents)
        return {
            "residents": matches[:limit],
            "count": len(matches),
        }

    async def handle_refresh(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        await coord.async_force_full_refresh()

    hass.services.async_register(
        DOMAIN,
        "open_gate",
        handle_open_gate,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Optional("control_id"): cv.string,
                vol.Optional("name"): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "add_visitor",
        handle_add_visitor,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Optional("household_id"): cv.string,
                vol.Required("name"): cv.string,
                vol.Optional("visitor_type_id"): cv.string,
                vol.Optional("validity", default="Temporary"): vol.In(
                    ["Temporary", "Permanent", "Annual"]
                ),
                vol.Optional("start_date"): cv.string,
                vol.Optional("end_date"): cv.string,
                vol.Optional("license_plate"): cv.string,
                vol.Optional("associated_plates"): [cv.string],
                vol.Optional("weekdays"): [
                    vol.In(["MO", "TU", "WE", "TH", "FR", "SA", "SU"])
                ],
                vol.Optional("notes"): cv.string,
                vol.Optional("email"): cv.string,
                vol.Optional("phone"): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "update_visitor",
        handle_update_visitor,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Required("visitor_id"): cv.string,
                vol.Optional("name"): cv.string,
                vol.Optional("start_date"): cv.string,
                vol.Optional("end_date"): cv.string,
                vol.Optional("license_plate"): cv.string,
                vol.Optional("weekdays"): [
                    vol.In(["MO", "TU", "WE", "TH", "FR", "SA", "SU"])
                ],
                vol.Optional("notes"): cv.string,
                vol.Optional("archive"): cv.boolean,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "remove_visitor",
        handle_remove_visitor,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Required("visitor_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        "get_visitor_pass",
        handle_get_visitor_pass,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Required("visitor_id"): cv.string,
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "add_safelist",
        handle_add_safelist,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Optional("household_id"): cv.string,
                vol.Required("guest_name"): cv.string,
                vol.Required("date"): cv.string,
                vol.Optional("license_plate"): cv.string,
                vol.Optional("make"): cv.string,
                vol.Optional("model"): cv.string,
                vol.Optional("color"): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "add_household_event",
        handle_add_household_event,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Optional("household_id"): cv.string,
                vol.Required("name"): cv.string,
                vol.Required("start_date"): cv.string,
                vol.Required("end_date"): cv.string,
                vol.Optional("description"): cv.string,
                vol.Optional("location"): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "upload_event_visitors",
        handle_upload_event_visitors,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Required("event_id"): cv.string,
                vol.Required("visitors"): [dict],
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "create_service_request",
        handle_create_service_request,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Optional("household_id"): cv.string,
                vol.Required("title"): cv.string,
                vol.Required("description"): cv.string,
                vol.Optional("location"): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "create_homewatch",
        handle_create_homewatch,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Optional("household_id"): cv.string,
                vol.Required("start_date"): cv.string,
                vol.Required("end_date"): cv.string,
                vol.Required("notes"): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "book_amenity",
        handle_book_amenity,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Optional("household_id"): cv.string,
                vol.Required("amenity_id"): cv.string,
                vol.Required("start_time"): cv.string,
                vol.Required("end_time"): cv.string,
                vol.Optional("notes"): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "get_access_logs",
        handle_get_access_logs,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Optional("household_id"): cv.string,
                vol.Optional("page", default=1): cv.positive_int,
                vol.Optional("limit", default=25): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=100)
                ),
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "search_resident_directory",
        handle_search_resident_directory,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Optional("query"): cv.string,
                vol.Optional("limit", default=25): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=100)
                ),
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "refresh",
        handle_refresh,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string}),
    )
