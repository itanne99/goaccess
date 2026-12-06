"""Data models and pure parsing helpers for the GoAccess integration."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .const import APP_ORIGIN


@dataclass(slots=True)
class OpenableControl:
    """Represents a remotely openable gate, amenity, or PDK door/device."""

    control_id: str
    kind: str  # "2n" | "amenity" | "pdk"
    target_id: str
    name: str
    subtitle: str | None = None
    category: str | None = None
    pdk_device_id: str | None = None


@dataclass(slots=True)
class HouseholdSnapshot:
    """Snapshot of a single GoAccess household and its sub-resources."""

    household_id: str
    name: str
    address: str
    lot_number: str | None = None
    is_tenant: bool = False
    raw: dict[str, Any] = field(default_factory=dict)
    visitors: list[dict[str, Any]] = field(default_factory=list)
    active_visitors: list[dict[str, Any]] = field(default_factory=list)
    banned_visitors: list[dict[str, Any]] = field(default_factory=list)
    vehicles: list[dict[str, Any]] = field(default_factory=list)
    pets: list[dict[str, Any]] = field(default_factory=list)
    fobs: list[dict[str, Any]] = field(default_factory=list)
    leases: list[dict[str, Any]] = field(default_factory=list)
    residents: list[dict[str, Any]] = field(default_factory=list)
    access_logs: list[dict[str, Any]] = field(default_factory=list)
    safelists: list[dict[str, Any]] = field(default_factory=list)
    homewatch: list[dict[str, Any]] = field(default_factory=list)
    household_events: list[dict[str, Any]] = field(default_factory=list)
    payments: list[dict[str, Any]] = field(default_factory=list)
    access_pass: dict[str, Any] | None = None


@dataclass(slots=True)
class GoAccessData:
    """Full coordinator snapshot for a GoAccess community session."""

    user: dict[str, Any]
    resident: dict[str, Any] | None
    community: dict[str, Any]
    community_id: str
    community_name: str
    timezone: str
    features: dict[str, Any]
    is_admin: bool
    households: dict[str, HouseholdSnapshot] = field(default_factory=dict)
    openable_controls: dict[str, OpenableControl] = field(default_factory=dict)
    visitor_types: list[dict[str, Any]] = field(default_factory=list)
    intercom_eligible: bool = False
    service_requests: list[dict[str, Any]] = field(default_factory=list)
    posts: list[dict[str, Any]] = field(default_factory=list)
    amenity_bookings: list[dict[str, Any]] = field(default_factory=list)
    calendar_events: list[dict[str, Any]] = field(default_factory=list)
    onsite_vehicles: list[dict[str, Any]] = field(default_factory=list)


def resolve_community_id(
    user: dict[str, Any],
    resident: dict[str, Any] | None = None,
    selected_household_id: str | None = None,
) -> str | None:
    """Resolve the active community_id for an admin or resident account.

    Mirrors AuthContext Oc(): non-admin residents derive community_id from their
    selected/default household in resident.household_info, falling back to
    user.community_id or any household entry with community_id.
    """
    is_admin = user.get("role") == "admin"
    households = [
        hh
        for hh in ((resident or {}).get("household_info") or [])
        if isinstance(hh, dict)
    ]

    if not is_admin and households:
        default_hid = (resident or {}).get("default_household_id")
        chosen = None
        if selected_household_id is not None:
            chosen = next(
                (hh for hh in households if str(hh.get("id")) == str(selected_household_id)),
                None,
            )
        if chosen is None and default_hid is not None:
            chosen = next(
                (hh for hh in households if str(hh.get("id")) == str(default_hid)),
                None,
            )
        if chosen is None:
            chosen = households[0]
        if chosen.get("community_id") is not None:
            return str(chosen["community_id"])

    if user.get("community_id") is not None:
        return str(user["community_id"])

    for hh in [*households, *(user.get("household_info") or [])]:
        if isinstance(hh, dict) and hh.get("community_id") is not None:
            return str(hh["community_id"])

    return None


def get_zoneinfo(tz_name: str | None) -> ZoneInfo:
    """Return a ZoneInfo for the community timezone, defaulting to UTC."""
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            pass
    return ZoneInfo("UTC")


def parse_datetime(value: Any, default_tz: ZoneInfo | None = None) -> datetime | None:
    """Parse an ISO-8601 or date string into a timezone-aware datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=default_tz or UTC)
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=default_tz or UTC)
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None

    if dt.tzinfo is None:
        return dt.replace(tzinfo=default_tz or UTC)
    return dt


def parse_date(value: Any) -> date | None:
    """Parse a date-like string or datetime into a date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    dt = parse_datetime(value)
    return dt.date() if dt is not None else None


def is_fob_expired(expiration_date: Any, tz_name: str | None = None, now: datetime | None = None) -> bool:
    """Return True when a fob expiration date is strictly in the past."""
    exp_date = parse_date(expiration_date)
    if exp_date is None:
        return False
    tz = get_zoneinfo(tz_name)
    current = (now or datetime.now(tz)).astimezone(tz).date()
    return exp_date < current


def resident_has_active_fob_access_groups(
    resident: dict[str, Any] | None,
    community_id: str,
    tz_name: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Mirror Hg(resident, communityId, timezone) from the web client."""
    if not resident:
        return False
    target_community = str(community_id)
    for hh in resident.get("household_info") or []:
        if not isinstance(hh, dict):
            continue
        if str(hh.get("community_id", "")) != target_community:
            continue
        for fob in hh.get("fobs") or []:
            if not isinstance(fob, dict):
                continue
            if fob.get("archive") is True:
                continue
            if is_fob_expired(fob.get("expiration_date"), tz_name, now):
                continue
            if fob.get("access_group_ids"):
                return True
    return False


def can_use_resident_amenity_control(
    community: dict[str, Any] | None,
    resident: dict[str, Any] | None,
    now: datetime | None = None,
) -> bool:
    """Mirror Ug(community, resident) from the GoAccess web client."""
    if not community:
        return False
    features = community.get("features") or {}
    if not features.get("enable_resident_amenity_control"):
        return False
    if not features.get("enable_resident_amenity_control_fobs_only"):
        return True
    community_id = str(community.get("id") or "")
    if not community_id:
        return False
    return resident_has_active_fob_access_groups(
        resident,
        community_id,
        community.get("timezone"),
        now,
    )


def build_openable_controls(
    user: dict[str, Any],
    resident: dict[str, Any] | None,
    community: dict[str, Any],
    resident_gates: list[dict[str, Any]] | None,
    access_groups: list[dict[str, Any]] | None,
    access_group_devices: list[dict[str, Any]] | None,
    now: datetime | None = None,
) -> dict[str, OpenableControl]:
    """Build all remotely openable gates, amenities, and PDK devices."""
    controls: dict[str, OpenableControl] = {}
    is_admin = user.get("role") == "admin"
    has_resident_id = user.get("resident_id") is not None
    can_amenity = is_admin or can_use_resident_amenity_control(community, resident, now)

    # 1. 2N / resident gates from GET api/v1/resident/gates
    for gate in resident_gates or []:
        if not isinstance(gate, dict) or gate.get("id") is None:
            continue
        target_id = str(gate["id"])
        control_id = f"2n:{target_id}"
        controls[control_id] = OpenableControl(
            control_id=control_id,
            kind="2n",
            target_id=target_id,
            name=str(gate.get("name") or f"Gate {target_id}"),
            category="gate",
        )

    # 2. Community amenities
    if can_amenity:
        seen_amenities: set[str] = set()
        for amenity in community.get("amenities") or []:
            if not isinstance(amenity, dict) or amenity.get("id") is None:
                continue
            target_id = str(amenity["id"])
            if target_id in seen_amenities:
                continue
            seen_amenities.add(target_id)
            category = amenity.get("category")
            if not is_admin and has_resident_id and category == "clubhouse":
                continue
            raw_name = str(amenity.get("name") or f"Amenity {target_id}")
            title = f"Court ({raw_name})" if category == "tennis" else raw_name
            control_id = f"amenity:{target_id}"
            controls[control_id] = OpenableControl(
                control_id=control_id,
                kind="amenity",
                target_id=target_id,
                name=title,
                subtitle=amenity.get("description") or None,
                category=str(category) if category is not None else None,
            )

    # 3. PDK access-group devices matching resident vehicle access groups
    if can_amenity:
        group_device_map: dict[Any, list[Any]] = {}
        for grp in access_groups or []:
            if not isinstance(grp, dict) or grp.get("id") is None:
                continue
            devices: list[Any] = []
            for rule in grp.get("rules") or []:
                if isinstance(rule, dict):
                    devices.extend(rule.get("devices") or [])
            group_device_map[grp["id"]] = devices

        resident_group_ids: set[Any] = set()
        for hh in (resident or {}).get("household_info") or []:
            if not isinstance(hh, dict):
                continue
            for veh in hh.get("vehicles") or []:
                if isinstance(veh, dict):
                    resident_group_ids.update(veh.get("access_group_ids") or [])

        allowed_device_ids: set[Any] = set()
        for gid in resident_group_ids:
            allowed_device_ids.update(group_device_map.get(gid, []))

        for dev in access_group_devices or []:
            if not isinstance(dev, dict) or dev.get("id") is None:
                continue
            dev_id = dev["id"]
            if dev_id not in allowed_device_ids:
                continue
            if not is_admin and not dev.get("enable_resident_app_access"):
                continue
            target_id = str(dev_id)
            control_id = f"pdk:{target_id}"
            controls[control_id] = OpenableControl(
                control_id=control_id,
                kind="pdk",
                target_id=target_id,
                name=str(dev.get("name") or "Device"),
                category="pdk",
                pdk_device_id=str(dev.get("pdk_device_id") or target_id),
            )

    return controls


def visitor_public_pass_url(visitor_id: str | int) -> str:
    """Return the public QR/virtual pass URL for a visitor."""
    return f"{APP_ORIGIN}/access/{visitor_id}"


def filter_active_visitors(
    visitors: list[dict[str, Any]] | None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return non-archived, non-banned, non-expired visitors."""
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)

    active: list[dict[str, Any]] = []
    for visitor in visitors or []:
        if not isinstance(visitor, dict):
            continue
        if visitor.get("archive") is True:
            continue
        if visitor.get("ban_scope"):
            continue
        end_dt = parse_datetime(visitor.get("end_date"))
        if end_dt is not None and end_dt < current:
            continue
        active.append(visitor)
    return active


def is_homewatch_active(
    entries: list[dict[str, Any]] | None,
    tz_name: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Return True if any non-archived homewatch period currently covers today."""
    tz = get_zoneinfo(tz_name)
    current = (now or datetime.now(tz)).astimezone(tz)
    today = current.date()
    for entry in entries or []:
        if not isinstance(entry, dict) or entry.get("archive") is True:
            continue
        start = parse_date(entry.get("start_date"))
        end = parse_date(entry.get("end_date"))
        if start and end:
            if start <= today <= end:
                return True
        elif start and start <= today:
            return True
    return False


def has_unread_payment_notifications(payments: list[dict[str, Any]] | None) -> bool:
    """Return True if any citation/payment entry has unread flags."""
    for item in payments or []:
        if not isinstance(item, dict):
            continue
        if item.get("unread") or item.get("unreadReplyId"):
            return True
    return False


def access_log_unique_id(log_entry: dict[str, Any]) -> str:
    """Derive a stable identifier for an access log row."""
    if log_entry.get("id") is not None:
        return str(log_entry["id"])
    fields = extract_access_log_fields(log_entry)
    return "|".join(
        str(val or "")
        for val in (
            fields["timestamp"],
            fields["gate"],
            fields["person"],
            fields["plate"],
            log_entry.get("status"),
        )
    )


def _clean_str(value: Any) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None


def extract_access_log_fields(log_entry: dict[str, Any]) -> dict[str, Any]:
    """Normalize person, company, gate, plate, and timestamp across log schemas."""
    person = (
        _clean_str(log_entry.get("user_name"))
        or _clean_str(log_entry.get("person"))
        or _clean_str(log_entry.get("guest_name"))
        or _clean_str(log_entry.get("visitor_name"))
        or _clean_str(log_entry.get("resident_name"))
    )
    company = _clean_str(log_entry.get("vendor_v2_name")) or _clean_str(
        log_entry.get("company")
    )
    gate = (
        _clean_str(log_entry.get("gate_name"))
        or _clean_str(log_entry.get("device_name"))
        or _clean_str(log_entry.get("amenity_name"))
    )
    vehicle = log_entry.get("vehicle")
    plate = _clean_str(log_entry.get("license_plate")) or _clean_str(
        log_entry.get("plate")
    )
    if not plate and isinstance(vehicle, dict):
        plate = _clean_str(vehicle.get("plate")) or _clean_str(
            vehicle.get("license_plate")
        )
    elif not plate and isinstance(vehicle, str):
        plate = _clean_str(vehicle)

    timestamp = log_entry.get("created_at") or log_entry.get("date_time")
    return {
        "person": person,
        "driver_name": _clean_str(log_entry.get("driver_name")),
        "company": company,
        "gate": gate,
        "plate": plate,
        "timestamp": timestamp,
        "accessor_type": _clean_str(log_entry.get("accessor_type")),
        "source": _clean_str(log_entry.get("_source")),
    }


def sanitize_access_log_summary(
    log_entry: dict[str, Any],
    *,
    compact: bool = False,
) -> dict[str, Any]:
    """Return a PII-safe access log summary for entity attributes."""
    fields = extract_access_log_fields(log_entry)
    event_type = classify_access_log_event(log_entry)
    if compact:
        compact_payload = {
            "id": log_entry.get("id"),
            "person": fields["person"],
            "driver_name": fields["driver_name"],
            "company": fields["company"],
            "gate": fields["gate"],
            "plate": fields["plate"],
            "event_type": event_type,
            "status": log_entry.get("status"),
            "created_at": fields["timestamp"],
        }
        return {k: v for k, v in compact_payload.items() if v is not None}

    return {
        "id": log_entry.get("id"),
        "person": fields["person"],
        "driver_name": fields["driver_name"],
        "company": fields["company"],
        "gate": fields["gate"],
        "plate": fields["plate"],
        "accessor_type": fields["accessor_type"],
        "access_type": _clean_str(log_entry.get("access_type")),
        "event_type": event_type,
        "status": log_entry.get("status"),
        "created_at": fields["timestamp"],
        "source": fields["source"],
        "visitor_id": log_entry.get("visitor_id"),
        "has_photo": bool(log_entry.get("photos")),
    }


def classify_access_log_event(log_entry: dict[str, Any]) -> str:
    """Classify an access log row into one of ACCESS_EVENT_TYPES."""
    status = str(log_entry.get("status") or "").strip().lower()
    if status in {"denied", "rejected", "blocked", "ban", "banned"}:
        return "access_denied"
    if log_entry.get("amenity_id") is not None or (
        log_entry.get("amenity_name") and log_entry.get("visitor_id") is None
    ):
        return "amenity_access"

    source = str(log_entry.get("_source") or "").strip().lower()
    log_id = str(log_entry.get("id") or "")
    created_by = str(log_entry.get("created_by") or "").strip().upper()
    accessor_type = str(log_entry.get("accessor_type") or "").strip().lower()

    if (
        source == "resident_device"
        or log_id.startswith("pdk-")
        or created_by == "PDK"
        or accessor_type in {"resident", "tenant"}
        or log_entry.get("resident_id") is not None
        or log_entry.get("resident_name")
    ):
        return "resident_entry"

    if (
        source == "household"
        or log_entry.get("visitor_id") is not None
        or log_entry.get("vendor_v2_id") is not None
        or log_entry.get("vendor_v2_name")
        or log_entry.get("company")
        or log_entry.get("user_name")
        or log_entry.get("guest_name")
        or log_entry.get("visitor_name")
        or accessor_type in {"visitor", "guest", "vendor", "contractor", "delivery"}
    ):
        return "visitor_entry"

    return "access_event"


def merge_access_logs(
    visitor_logs: list[dict[str, Any]] | None,
    resident_logs: list[dict[str, Any]] | None,
    *,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Merge household gate logs and resident device logs, newest first."""
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    for source_name, rows in (
        ("household", visitor_logs or []),
        ("resident_device", resident_logs or []),
    ):
        for row in rows:
            if not isinstance(row, dict):
                continue
            item = dict(row)
            item.setdefault("_source", source_name)
            uid = access_log_unique_id(item)
            if uid in seen:
                continue
            seen.add(uid)
            merged.append(item)

    min_dt = datetime.min.replace(tzinfo=UTC)

    def _sort_ts(row: dict[str, Any]) -> datetime:
        ts = parse_datetime(row.get("created_at") or row.get("date_time"))
        return ts.astimezone(UTC) if ts is not None else min_dt

    merged.sort(key=_sort_ts, reverse=True)
    return merged[:limit]


def latest_log_timestamp(logs: list[dict[str, Any]] | None) -> datetime | None:
    """Return the newest UTC timestamp across a list of access log rows."""
    newest: datetime | None = None
    for row in logs or []:
        if not isinstance(row, dict):
            continue
        ts = parse_datetime(row.get("created_at") or row.get("date_time"))
        if ts is None:
            continue
        ts_utc = ts.astimezone(UTC)
        if newest is None or ts_utc > newest:
            newest = ts_utc
    return newest


def diff_new_access_logs(
    seen_ids: set[str],
    current_logs: list[dict[str, Any]] | None,
    *,
    high_water_ts: datetime | None = None,
    now: datetime | None = None,
    max_age: timedelta | None = None,
    skew_tolerance: timedelta = timedelta(minutes=2),
) -> list[dict[str, Any]]:
    """Return unseen, recent access logs ordered oldest-to-newest."""
    current_utc = (now or datetime.now(UTC)).astimezone(UTC)
    hw_utc = high_water_ts.astimezone(UTC) if high_water_ts is not None else None
    min_allowed: datetime | None = None
    if hw_utc is not None:
        min_allowed = hw_utc - skew_tolerance
    if max_age is not None:
        age_cutoff = current_utc - max_age
        min_allowed = max(min_allowed, age_cutoff) if min_allowed is not None else age_cutoff

    unseen: list[tuple[datetime, int, dict[str, Any]]] = []
    min_dt = datetime.min.replace(tzinfo=UTC)
    for idx, row in enumerate(current_logs or []):
        if not isinstance(row, dict):
            continue
        uid = access_log_unique_id(row)
        if uid in seen_ids:
            continue
        row_ts = parse_datetime(row.get("created_at") or row.get("date_time"))
        if row_ts is not None:
            row_ts_utc = row_ts.astimezone(UTC)
            if min_allowed is not None and row_ts_utc < min_allowed:
                continue
            sort_ts = row_ts_utc
        else:
            sort_ts = min_dt
        # Preserve chronological order; for ties in newest-first input, higher index is older
        unseen.append((sort_ts, -idx, row))

    unseen.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in unseen]


def normalize_calendar_items(
    calendar_events: list[dict[str, Any]] | None,
    amenity_bookings: list[dict[str, Any]] | None,
    household_events: list[dict[str, Any]] | None,
    tz_name: str | None = None,
) -> list[dict[str, Any]]:
    """Normalize community events, amenity bookings, and household events for CalendarEntity."""
    tz = get_zoneinfo(tz_name)
    items: list[dict[str, Any]] = []

    def _add_item(
        *,
        uid: str,
        summary: str,
        start_raw: Any,
        end_raw: Any,
        description: str | None = None,
        location: str | None = None,
        source: str,
    ) -> None:
        if not summary or start_raw is None:
            return
        start_str = str(start_raw).strip()
        is_date_only = len(start_str) == 10 and start_str.count("-") == 2
        if is_date_only:
            s_date = parse_date(start_str)
            e_date = parse_date(end_raw) or s_date
            if s_date is None or e_date is None:
                return
            if e_date <= s_date:
                from datetime import timedelta

                e_date = s_date + timedelta(days=1)
            items.append(
                {
                    "uid": uid,
                    "summary": summary,
                    "start": s_date,
                    "end": e_date,
                    "description": description,
                    "location": location,
                    "source": source,
                }
            )
            return

        s_dt = parse_datetime(start_raw, tz)
        if s_dt is None:
            return
        e_dt = parse_datetime(end_raw, tz)
        if e_dt is None or e_dt <= s_dt:
            from datetime import timedelta

            e_dt = s_dt + timedelta(hours=1)
        items.append(
            {
                "uid": uid,
                "summary": summary,
                "start": s_dt.astimezone(tz),
                "end": e_dt.astimezone(tz),
                "description": description,
                "location": location,
                "source": source,
            }
        )

    for ev in calendar_events or []:
        if not isinstance(ev, dict) or ev.get("archive") is True:
            continue
        _add_item(
            uid=f"cal:{ev.get('id', ev.get('title', ''))}",
            summary=str(ev.get("title") or ev.get("name") or "Community Event"),
            start_raw=ev.get("start_date") or ev.get("start_time") or ev.get("date"),
            end_raw=ev.get("end_date") or ev.get("end_time"),
            description=ev.get("description") or None,
            location=ev.get("location") or None,
            source="community_calendar",
        )

    for booking in amenity_bookings or []:
        if not isinstance(booking, dict) or booking.get("archive") is True:
            continue
        if str(booking.get("status") or "").lower() in {"cancelled", "canceled"}:
            continue
        amenity_name = (
            booking.get("amenity_name")
            or (booking.get("amenity") or {}).get("name")
            or booking.get("title")
            or "Amenity Booking"
        )
        _add_item(
            uid=f"booking:{booking.get('id', amenity_name)}",
            summary=str(amenity_name),
            start_raw=booking.get("start_time") or booking.get("start_date") or booking.get("date"),
            end_raw=booking.get("end_time") or booking.get("end_date"),
            description=booking.get("notes") or booking.get("description") or None,
            location=booking.get("location") or None,
            source="amenity_booking",
        )

    for hev in household_events or []:
        if not isinstance(hev, dict) or hev.get("archive") is True:
            continue
        _add_item(
            uid=f"hhevent:{hev.get('id', hev.get('name', ''))}",
            summary=str(hev.get("name") or hev.get("title") or "Household Event"),
            start_raw=hev.get("start_date") or hev.get("date"),
            end_raw=hev.get("end_date"),
            description=hev.get("description") or hev.get("notes") or None,
            location=hev.get("location") or None,
            source="household_event",
        )

    def _sort_key(item: dict[str, Any]) -> datetime:
        st = item["start"]
        if isinstance(st, datetime):
            return st
        return datetime(st.year, st.month, st.day, tzinfo=tz)

    items.sort(key=_sort_key)
    return items
