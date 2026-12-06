"""DataUpdateCoordinator for GoAccess."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
import logging
import time
from typing import Any, TypeVar

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    GoAccessApiError,
    GoAccessAuthError,
    GoAccessClient,
    GoAccessConnectionError,
    GoAccessNotFoundError,
    GoAccessPermissionError,
)
from .const import (
    ACCESS_LOG_PAGE_LIMIT,
    CONF_COMMUNITY_ID,
    CONF_ENABLE_ACCESS_LOGS,
    CONF_ENABLE_COMMUNITY_DATA,
    CONF_HOUSEHOLDS,
    CONF_SCAN_INTERVAL,
    CONF_USER_ID,
    DEFAULT_ENABLE_ACCESS_LOGS,
    DEFAULT_ENABLE_COMMUNITY_DATA,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_ACCESS_LOG,
)
from .models import (
    GoAccessData,
    HouseholdSnapshot,
    access_log_unique_id,
    build_openable_controls,
    can_use_resident_amenity_control,
    classify_access_log_event,
    diff_new_access_logs,
    extract_access_log_fields,
    filter_active_visitors,
    get_zoneinfo,
    latest_log_timestamp,
    merge_access_logs,
    resolve_community_id,
)

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")

SLOW_POLL_INTERVAL = 300.0
STATIC_POLL_INTERVAL = 1800.0

type GoAccessConfigEntry = ConfigEntry[GoAccessCoordinator]


class GoAccessCoordinator(DataUpdateCoordinator[GoAccessData]):
    """Coordinate polling and event dispatch for a GoAccess community account."""

    config_entry: GoAccessConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: GoAccessConfigEntry,
        client: GoAccessClient,
    ) -> None:
        self.client = client
        self._user_id: str | None = entry.data.get(CONF_USER_ID)
        self._community_id: str | None = entry.data.get(CONF_COMMUNITY_ID)
        self._selected_households: set[str] = {
            str(hid) for hid in (entry.data.get(CONF_HOUSEHOLDS) or [])
        }
        self._seen_log_ids: dict[str, set[str]] = {}
        self._seeded_logs: set[str] = set()
        self._visitor_logs_cache: dict[str, list[dict[str, Any]]] = {}
        self._resident_logs_cache: dict[str, list[dict[str, Any]]] = {}
        self._high_water_ts: dict[tuple[str, str], datetime] = {}
        self._access_pass_cache: dict[str, dict[str, Any]] = {}
        self._log_listeners: dict[str, list[Callable[[str, dict[str, Any]], None]]] = {}
        self.last_options: dict[str, Any] = dict(entry.options)
        self._last_slow_refresh: float = 0.0
        self._last_static_refresh: float = 0.0

        scan_interval = int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=scan_interval),
        )

    @property
    def enable_access_logs(self) -> bool:
        """Return whether household access log polling is enabled."""
        return bool(
            self.config_entry.options.get(
                CONF_ENABLE_ACCESS_LOGS, DEFAULT_ENABLE_ACCESS_LOGS
            )
        )

    @property
    def enable_community_data(self) -> bool:
        """Return whether community-wide data (calendar, posts, requests) is polled."""
        return bool(
            self.config_entry.options.get(
                CONF_ENABLE_COMMUNITY_DATA, DEFAULT_ENABLE_COMMUNITY_DATA
            )
        )

    @callback
    def register_access_log_listener(
        self,
        household_id: str,
        listener: Callable[[str, dict[str, Any]], None],
    ) -> Callable[[], None]:
        """Register a listener for newly arrived household access log entries."""
        hid = str(household_id)
        self._log_listeners.setdefault(hid, []).append(listener)

        def _remove() -> None:
            listeners = self._log_listeners.get(hid)
            if listeners and listener in listeners:
                listeners.remove(listener)

        return _remove

    async def _optional(
        self,
        coro: Coroutine[Any, Any, _T],
        default: _T,
        label: str,
    ) -> _T:
        """Execute an optional API call, ignoring 403/404 or feature-disabled errors."""
        try:
            return await coro
        except GoAccessAuthError:
            raise
        except (GoAccessPermissionError, GoAccessNotFoundError) as err:
            _LOGGER.debug("Skipping optional endpoint %s: %s", label, err)
            return default
        except GoAccessApiError as err:
            _LOGGER.debug("Optional endpoint %s returned error: %s", label, err)
            return default

    async def async_refresh_access_pass(self, household_id: str) -> dict[str, Any]:
        """Fetch and cache the resident digital QR access pass for a household."""
        uid = self.data.user.get("id") if self.data else self._user_id
        result = await self.client.async_get_resident_access_pass(
            household_id,
            user_id=str(uid) if uid else None,
        )
        self._access_pass_cache[str(household_id)] = result
        if self.data and str(household_id) in self.data.households:
            self.data.households[str(household_id)].access_pass = result
            self.async_set_updated_data(self.data)
        return result

    async def async_force_full_refresh(self) -> None:
        """Reset tiered caches and run an immediate full coordinator refresh."""
        self._last_slow_refresh = 0.0
        self._last_static_refresh = 0.0
        await self.async_request_refresh()

    async def _async_fetch_source_logs(
        self,
        hid: str,
        *,
        resident_endpoint: bool,
        cache: dict[str, list[dict[str, Any]]],
        label: str,
    ) -> list[dict[str, Any]]:
        """Fetch logs for one source, retaining cached rows on transient errors."""
        try:
            resp = await self.client.async_get_household_access_logs(
                hid,
                page=1,
                limit=ACCESS_LOG_PAGE_LIMIT,
                resident_endpoint=resident_endpoint,
            )
        except GoAccessAuthError:
            raise
        except (GoAccessPermissionError, GoAccessNotFoundError) as err:
            _LOGGER.debug("Skipping %s: %s", label, err)
            cache[hid] = []
            return []
        except GoAccessApiError as err:
            prev = cache.get(hid, [])
            _LOGGER.debug(
                "Transient error fetching %s; retaining %d cached rows: %s",
                label,
                len(prev),
                err,
            )
            return prev

        raw = resp.get("data") if isinstance(resp, dict) else None
        rows = [row for row in raw if isinstance(row, dict)] if isinstance(raw, list) else []
        cache[hid] = rows
        return rows

    async def _async_fetch_household_logs(
        self,
        hid: str,
        features: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Fetch and merge household visitor gate logs and resident PDK logs."""
        if not self.enable_access_logs:
            return []

        visitor_coro = self._async_fetch_source_logs(
            hid,
            resident_endpoint=False,
            cache=self._visitor_logs_cache,
            label=f"access_logs:{hid}",
        )
        if not features.get("disable_resident_access_logs"):
            resident_coro = self._async_fetch_source_logs(
                hid,
                resident_endpoint=True,
                cache=self._resident_logs_cache,
                label=f"resident_access_logs:{hid}",
            )
            visitor_rows, resident_rows = await asyncio.gather(
                visitor_coro, resident_coro
            )
        else:
            visitor_rows = await visitor_coro
            self._resident_logs_cache[hid] = []
            resident_rows = []

        return merge_access_logs(
            visitor_rows,
            resident_rows,
            limit=ACCESS_LOG_PAGE_LIMIT,
        )

    async def _async_update_data(self) -> GoAccessData:
        """Fetch user, resident, community, household, and feature-gated resources."""
        try:
            now_mono = time.monotonic()
            cached = self.data
            if (
                cached is not None
                and (now_mono - self._last_slow_refresh) < SLOW_POLL_INTERVAL
            ):
                tz_now = datetime.now(get_zoneinfo(cached.timezone))
                hids = list(cached.households)
                logs_list = await asyncio.gather(
                    *(
                        self._async_fetch_household_logs(hid, cached.features)
                        for hid in hids
                    )
                )
                for hid, access_logs in zip(hids, logs_list, strict=True):
                    hh = cached.households[hid]
                    hh.access_logs = access_logs
                    hh.active_visitors = filter_active_visitors(hh.visitors, tz_now)
                    self._process_new_access_logs(hid, hh.name, access_logs)
                return cached

            if not self._user_id:
                token = await self.client.async_refresh_session(force=False)
                self._user_id = token.user_id

            user = await self.client.async_get_user(self._user_id)
            if not user:
                raise UpdateFailed("GoAccess user profile returned empty response")

            self._user_id = str(user.get("id") or self._user_id or "")
            is_admin = user.get("role") == "admin"
            has_resident = user.get("resident_id") is not None

            resident: dict[str, Any] | None = None
            if has_resident or user.get("community_id") is None:
                resident = await self._optional(
                    self.client.async_get_resident(self._user_id),
                    {},
                    "resident",
                )

            preferred_hid = (
                next(iter(self._selected_households))
                if len(self._selected_households) == 1
                else None
            )
            community_id = str(
                resolve_community_id(user, resident, preferred_hid)
                or self._community_id
                or ""
            )
            if not community_id:
                raise UpdateFailed("No community_id associated with this GoAccess account")
            self._community_id = community_id
            self.client.community_id = community_id

            # Static-tier community metadata & remote controls (refreshed every 30m)
            static_stale = (
                cached is None
                or cached.community_id != community_id
                or (now_mono - self._last_static_refresh) >= STATIC_POLL_INTERVAL
            )
            if static_stale:
                community = await self.client.async_get_community(community_id)
                community_name = str(community.get("name") or f"Community {community_id}")
                tz_name = str(community.get("timezone") or "UTC")
                features = dict(community.get("features") or {})
            else:
                assert cached is not None
                community = cached.community
                community_name = cached.community_name
                tz_name = cached.timezone
                features = cached.features

            # Determine households visible to this account
            raw_households: dict[str, dict[str, Any]] = {}
            for hh in (resident or {}).get("household_info") or []:
                if isinstance(hh, dict) and hh.get("id") is not None:
                    raw_households[str(hh["id"])] = hh
            for hh in user.get("household_info") or []:
                if isinstance(hh, dict) and hh.get("id") is not None:
                    raw_households.setdefault(str(hh["id"]), hh)

            if is_admin and not raw_households:
                admin_hhs = await self._optional(
                    self.client.async_get_households(),
                    [],
                    "admin_households",
                )
                for hh in admin_hhs:
                    if isinstance(hh, dict) and hh.get("id") is not None:
                        raw_households[str(hh["id"])] = hh

            if self._selected_households:
                target_ids = [
                    hid for hid in raw_households if hid in self._selected_households
                ] or list(raw_households)
            else:
                target_ids = list(raw_households)

            can_amenity = is_admin or can_use_resident_amenity_control(
                community, resident
            )

            if static_stale:
                vt_coro = self._optional(
                    self.client.async_get_visitor_types(community_id),
                    [],
                    "visitor_types",
                )
                if can_amenity:
                    visitor_types, resident_gates, access_groups, access_group_devices = (
                        await asyncio.gather(
                            vt_coro,
                            self._optional(
                                self.client.async_get_resident_gates(community_id),
                                [],
                                "resident_gates",
                            ),
                            self._optional(
                                self.client.async_get_access_groups(),
                                [],
                                "access_groups",
                            ),
                            self._optional(
                                self.client.async_get_access_group_devices(),
                                [],
                                "access_group_devices",
                            ),
                        )
                    )
                else:
                    visitor_types = await vt_coro
                    resident_gates, access_groups, access_group_devices = [], [], []

                openable_controls = build_openable_controls(
                    user=user,
                    resident=resident,
                    community=community,
                    resident_gates=resident_gates,
                    access_groups=access_groups,
                    access_group_devices=access_group_devices,
                )
                if features.get("enable_voip_calls"):
                    elig = await self._optional(
                        self.client.async_get_intercom_eligibility(),
                        {},
                        "intercom_eligibility",
                    )
                    intercom_eligible = bool(elig.get("enabled"))
                else:
                    intercom_eligible = False
                self._last_static_refresh = now_mono
            else:
                assert cached is not None
                visitor_types = cached.visitor_types
                openable_controls = cached.openable_controls
                intercom_eligible = cached.intercom_eligible

            # Slow-tier community & household-wide endpoints fetched concurrently
            async def _noop(default: Any) -> Any:
                return default

            banned_coro = (
                self._optional(
                    self.client.async_get_banned_visitors(), [], "banned_visitors"
                )
                if features.get("enable_banned_visitors")
                else _noop([])
            )
            homewatch_coro = (
                self._optional(self.client.async_get_homewatch(), [], "homewatch")
                if not features.get("disable_resident_out_of_town")
                else _noop([])
            )
            hh_events_coro = (
                self._optional(
                    self.client.async_get_household_events(), [], "household_events"
                )
                if features.get("enable_household_events")
                else _noop([])
            )

            if self.enable_community_data:
                sr_coro = (
                    self._optional(
                        self.client.async_get_service_requests(
                            community_id=community_id
                        ),
                        [],
                        "service_requests",
                    )
                    if features.get("enable_service_requests")
                    else _noop([])
                )
                posts_coro = (
                    self._optional(
                        self.client.async_get_posts(community_id), [], "posts"
                    )
                    if features.get("enable_community_marketplace")
                    else _noop([])
                )
                bookings_coro = (
                    self._optional(
                        self.client.async_get_amenity_bookings(),
                        [],
                        "amenity_bookings",
                    )
                    if (features.get("enable_amenities") or features.get("enable_tennis"))
                    else _noop([])
                )
                if features.get("enable_calendar"):
                    tz = get_zoneinfo(tz_name)
                    now_local = datetime.now(tz)
                    month_cur = now_local.strftime("%Y-%m")
                    next_month_dt = now_local.replace(day=28) + timedelta(days=4)
                    month_next = next_month_dt.strftime("%Y-%m")
                    cal_cur_coro = self._optional(
                        self.client.async_get_calendar_events(month_cur),
                        [],
                        f"calendar:{month_cur}",
                    )
                    cal_next_coro = self._optional(
                        self.client.async_get_calendar_events(month_next),
                        [],
                        f"calendar:{month_next}",
                    )
                else:
                    cal_cur_coro = _noop([])
                    cal_next_coro = _noop([])
                onsite_coro = (
                    self._optional(
                        self.client.async_get_onsite_vehicles(),
                        [],
                        "onsite_vehicles",
                    )
                    if (features.get("enable_onsite_tracking") and is_admin)
                    else _noop([])
                )
            else:
                sr_coro = _noop([])
                posts_coro = _noop([])
                bookings_coro = _noop([])
                cal_cur_coro = _noop([])
                cal_next_coro = _noop([])
                onsite_coro = _noop([])

            (
                banned_all,
                homewatch_all,
                household_events_all,
                service_requests,
                posts,
                amenity_bookings,
                ev_cur,
                ev_next,
                onsite_vehicles,
            ) = await asyncio.gather(
                banned_coro,
                homewatch_coro,
                hh_events_coro,
                sr_coro,
                posts_coro,
                bookings_coro,
                cal_cur_coro,
                cal_next_coro,
                onsite_coro,
            )

            calendar_events: list[dict[str, Any]] = []
            seen_ev: set[str] = set()
            for ev in [*ev_cur, *ev_next]:
                eid = str(ev.get("id") or f"{ev.get('title')}:{ev.get('start_date')}")
                if eid not in seen_ev:
                    seen_ev.add(eid)
                    calendar_events.append(ev)

            # Build per-household snapshots concurrently
            tz_now = datetime.now(get_zoneinfo(tz_name))

            async def _fetch_household_bundle(
                hid: str,
            ) -> tuple[str, dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
                base = raw_households[hid]
                detail_coro = self._optional(
                    self.client.async_get_household(hid), {}, f"household:{hid}"
                )
                safelists_coro = (
                    self._optional(
                        self.client.async_get_household_safelists(hid),
                        [],
                        f"safelists:{hid}",
                    )
                    if features.get("enable_safelist")
                    else _noop([])
                )
                logs_coro = self._async_fetch_household_logs(hid, features)
                payments_coro = self._optional(
                    self.client.async_get_resident_payments(hid),
                    [],
                    f"payments:{hid}",
                )
                detail, safelists, access_logs, payments = await asyncio.gather(
                    detail_coro, safelists_coro, logs_coro, payments_coro
                )
                merged = {**base, **{k: v for k, v in detail.items() if v is not None}}
                return hid, merged, safelists, access_logs, payments

            hh_bundles = await asyncio.gather(
                *(_fetch_household_bundle(hid) for hid in target_ids)
            )

            households: dict[str, HouseholdSnapshot] = {}
            for hid, hh, safelists, access_logs, payments in hh_bundles:
                visitors = [
                    v for v in (hh.get("visitor_info") or []) if isinstance(v, dict)
                ]
                active_visitors = filter_active_visitors(visitors, tz_now)

                hh_banned = [
                    b for b in banned_all
                    if isinstance(b, dict) and (b.get("household_id") is None or str(b.get("household_id")) == hid)
                ]
                hh_homewatch = [
                    hw for hw in homewatch_all
                    if isinstance(hw, dict) and str(hw.get("household_id", "")) == hid
                ]
                hh_events = [
                    ev for ev in (hh.get("household_events") or household_events_all)
                    if isinstance(ev, dict) and (ev.get("household_id") is None or str(ev.get("household_id")) == hid)
                ]

                lot_num = hh.get("lot_number")
                address = str(hh.get("address") or "")
                hh_name = address or (f"Lot {lot_num}" if lot_num else f"Household {hid}")

                households[hid] = HouseholdSnapshot(
                    household_id=hid,
                    name=hh_name,
                    address=address,
                    lot_number=str(lot_num) if lot_num is not None else None,
                    is_tenant=bool(hh.get("is_tenant") or (resident or {}).get("is_tenant")),
                    raw=hh,
                    visitors=visitors,
                    active_visitors=active_visitors,
                    banned_visitors=hh_banned,
                    vehicles=[v for v in (hh.get("vehicles") or []) if isinstance(v, dict) and not v.get("archive")],
                    pets=[p for p in (hh.get("pet_info") or []) if isinstance(p, dict) and not p.get("archive")],
                    fobs=[f for f in (hh.get("fobs") or []) if isinstance(f, dict) and not f.get("archive")],
                    leases=[l for l in (hh.get("leases") or []) if isinstance(l, dict)],
                    residents=[r for r in (hh.get("user_info") or []) if isinstance(r, dict) and not r.get("archive")],
                    access_logs=access_logs,
                    safelists=safelists,
                    homewatch=hh_homewatch,
                    household_events=hh_events,
                    payments=payments,
                    access_pass=self._access_pass_cache.get(hid),
                )
                self._process_new_access_logs(hid, hh_name, access_logs)

            self._last_slow_refresh = time.monotonic()
            return GoAccessData(
                user=user,
                resident=resident,
                community=community,
                community_id=community_id,
                community_name=community_name,
                timezone=tz_name,
                features=features,
                is_admin=is_admin,
                households=households,
                openable_controls=openable_controls,
                visitor_types=visitor_types,
                intercom_eligible=intercom_eligible,
                service_requests=service_requests,
                posts=posts,
                amenity_bookings=amenity_bookings,
                calendar_events=calendar_events,
                onsite_vehicles=onsite_vehicles,
            )

        except GoAccessAuthError as err:
            raise ConfigEntryAuthFailed(f"GoAccess authentication failed: {err}") from err
        except GoAccessConnectionError as err:
            raise UpdateFailed(f"Unable to reach GoAccess: {err}") from err
        except GoAccessApiError as err:
            raise UpdateFailed(f"GoAccess API error: {err}") from err

    @callback
    def _process_new_access_logs(
        self,
        household_id: str,
        household_name: str,
        access_logs: list[dict[str, Any]],
    ) -> None:
        """Seed or diff per-source access logs and fire HA bus & EventEntity notifications."""
        tagged_visitor = [
            {**row, "_source": row.get("_source") or "household"}
            for row in self._visitor_logs_cache.get(household_id, [])
            if isinstance(row, dict)
        ]
        tagged_resident = [
            {**row, "_source": row.get("_source") or "resident_device"}
            for row in self._resident_logs_cache.get(household_id, [])
            if isinstance(row, dict)
        ]
        if not tagged_visitor and not tagged_resident and access_logs:
            tagged_visitor = [dict(row) for row in access_logs if isinstance(row, dict)]

        now_utc = datetime.now(UTC)
        if household_id not in self._seeded_logs:
            seeded: set[str] = set()
            for source_name, source_rows in (
                ("household", tagged_visitor),
                ("resident_device", tagged_resident),
            ):
                for row in source_rows:
                    seeded.add(access_log_unique_id(row))
                self._high_water_ts[(household_id, source_name)] = (
                    latest_log_timestamp(source_rows) or now_utc
                )
            self._seen_log_ids[household_id] = seeded
            self._seeded_logs.add(household_id)
            return

        seen = self._seen_log_ids.setdefault(household_id, set())
        new_rows: list[dict[str, Any]] = []
        for source_name, source_rows in (
            ("household", tagged_visitor),
            ("resident_device", tagged_resident),
        ):
            hw_key = (household_id, source_name)
            source_new = diff_new_access_logs(
                seen,
                source_rows,
                high_water_ts=self._high_water_ts.get(hw_key),
                now=now_utc,
                max_age=timedelta(minutes=15),
            )
            new_rows.extend(source_new)
            for row in source_rows:
                seen.add(access_log_unique_id(row))
            latest_ts = latest_log_timestamp(source_rows)
            if latest_ts is not None:
                prev_hw = self._high_water_ts.get(hw_key)
                if prev_hw is None or latest_ts > prev_hw:
                    self._high_water_ts[hw_key] = latest_ts

        if not new_rows:
            return

        new_rows.sort(
            key=lambda row: latest_log_timestamp([row]) or datetime.min.replace(tzinfo=UTC)
        )
        listeners = list(self._log_listeners.get(household_id, []))
        for row in new_rows:
            seen.add(access_log_unique_id(row))
            event_type = classify_access_log_event(row)
            fields = extract_access_log_fields(row)
            payload = {
                "household_id": household_id,
                "household_name": household_name,
                "event_type": event_type,
                "log_id": row.get("id"),
                "source": fields["source"],
                "person": fields["person"],
                "driver_name": fields["driver_name"],
                "guest_name": (
                    fields["person"]
                    if event_type == "visitor_entry"
                    else (row.get("guest_name") or row.get("visitor_name"))
                ),
                "resident_name": (
                    fields["person"]
                    if event_type == "resident_entry"
                    else row.get("resident_name")
                ),
                "company": fields["company"],
                "gate_name": fields["gate"],
                "license_plate": fields["plate"],
                "accessor_type": fields["accessor_type"],
                "status": row.get("status"),
                "created_at": fields["timestamp"],
            }
            self.hass.bus.async_fire(EVENT_ACCESS_LOG, payload)
            for listener in listeners:
                listener(event_type, payload)

        # Bound seen ID cache size using both full source caches
        if len(seen) > 500:
            self._seen_log_ids[household_id] = {
                access_log_unique_id(row)
                for row in [*tagged_visitor, *tagged_resident, *new_rows]
            }
