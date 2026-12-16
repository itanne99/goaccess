"""Unit tests for GoAccess API client, auth refresh, and pure model helpers."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
import importlib.util
from pathlib import Path
import sys
import time
import types
import unittest
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = ROOT / "custom_components" / "goaccess"


def _load_submodule(name: str):
    """Load const/models/api directly without importing HA-dependent __init__.py."""
    if "custom_components" not in sys.modules:
        cc = types.ModuleType("custom_components")
        cc.__path__ = [str(ROOT / "custom_components")]
        sys.modules["custom_components"] = cc
    if "custom_components.goaccess" not in sys.modules:
        pkg = types.ModuleType("custom_components.goaccess")
        pkg.__path__ = [str(PKG_DIR)]
        sys.modules["custom_components.goaccess"] = pkg
    full_name = f"custom_components.goaccess.{name}"
    if full_name in sys.modules:
        return sys.modules[full_name]
    spec = importlib.util.spec_from_file_location(full_name, PKG_DIR / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = mod
    spec.loader.exec_module(mod)
    return mod


const = _load_submodule("const")
models = _load_submodule("models")
api = _load_submodule("api")


class _FakeResponse:
    """Minimal async context manager mimicking aiohttp.ClientResponse."""

    def __init__(self, status: int, body: Any) -> None:
        self.status = status
        self.ok = 200 <= status < 300
        self._body = body

    async def json(self, content_type: str | None = None) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class _FakeSession:
    """Scriptable fake aiohttp.ClientSession."""

    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json: Any = None,
        timeout: Any = None,
    ) -> _FakeResponse:
        self.calls.append({"method": method, "url": url, "headers": headers or {}, "json": json})
        if not self._responses:
            raise AssertionError(f"Unexpected HTTP call: {method} {url}")
        return self._responses.pop(0)


class TestGoAccessAuthAndClient(unittest.IsolatedAsyncioTestCase):
    """Test Supabase auth flows, refresh locking, 401 retry, and REST helpers."""

    async def test_password_login_and_community_injection(self) -> None:
        rotated: list[str] = []
        session = _FakeSession(
            [
                _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-1",
                        "refresh_token": "rt-1",
                        "expires_in": 3600,
                        "user": {"id": "user-uuid-1", "email": "alice@example.com"},
                    },
                ),
                _FakeResponse(
                    200,
                    {
                        "data": {
                            "id": "user-uuid-1",
                            "community_id": "42",
                            "resident_id": "res-7",
                        }
                    },
                ),
                _FakeResponse(
                    200,
                    {
                        "data": [{"id": "g1", "name": "North Gate"}],
                    },
                ),
            ]
        )
        client = api.GoAccessClient(session=session, on_token_update=rotated.append)  # type: ignore[arg-type]

        token = await client.async_login_password(" alice@example.com ", "secret123")
        self.assertEqual(token.access_token, "jwt-1")
        self.assertEqual(token.user_id, "user-uuid-1")
        self.assertEqual(rotated, ["rt-1"])

        user = await client.async_get_user()
        self.assertEqual(user["community_id"], "42")
        self.assertEqual(client.community_id, "42")

        gates = await client.async_get_resident_gates()
        self.assertEqual(len(gates), 1)
        self.assertIn("community_id=42", session.calls[2]["url"])
        self.assertEqual(
            session.calls[2]["headers"]["Authorization"],
            "Bearer jwt-1",
        )

    async def test_otp_send_and_verify(self) -> None:
        session = _FakeSession(
            [
                _FakeResponse(200, {}),
                _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-otp",
                        "refresh_token": "rt-otp",
                        "expires_in": 3600,
                        "user": {"id": "u-otp"},
                    },
                ),
            ]
        )
        client = api.GoAccessClient(session=session)  # type: ignore[arg-type]
        await client.async_send_otp("bob@example.com")
        self.assertEqual(
            session.calls[0]["json"],
            {"email": "bob@example.com", "create_user": False},
        )
        token = await client.async_verify_otp("bob@example.com", " 123456 ")
        self.assertEqual(token.access_token, "jwt-otp")
        self.assertEqual(
            session.calls[1]["json"],
            {"email": "bob@example.com", "token": "123456", "type": "email"},
        )

    async def test_401_triggers_single_refresh_and_retry(self) -> None:
        rotated: list[str] = []
        session = _FakeSession(
            [
                _FakeResponse(401, {"code": "auth/invalid-user-token", "message": "expired"}),
                _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-new",
                        "refresh_token": "rt-new",
                        "expires_in": 3600,
                        "user": {"id": "u1"},
                    },
                ),
                _FakeResponse(200, {"data": [{"id": "v1", "name": "Guest"}]}),
            ]
        )
        client = api.GoAccessClient(
            session=session,  # type: ignore[arg-type]
            refresh_token="rt-old",
            access_token="jwt-old",
            expires_at=time.time() + 1800,
            community_id="10",
            on_token_update=rotated.append,
        )
        visitors = await client.async_get_visitors()
        self.assertEqual(visitors, [{"id": "v1", "name": "Guest"}])
        self.assertEqual(rotated, ["rt-new"])
        self.assertEqual(session.calls[2]["headers"]["Authorization"], "Bearer jwt-new")

    async def test_concurrent_refresh_uses_lock_once(self) -> None:
        session = _FakeSession(
            [
                _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-refreshed",
                        "refresh_token": "rt-2",
                        "expires_in": 3600,
                        "user": {"id": "u1"},
                    },
                )
            ]
        )
        client = api.GoAccessClient(
            session=session,  # type: ignore[arg-type]
            refresh_token="rt-1",
            access_token=None,
            expires_at=0.0,
        )
        t1, t2 = await asyncio.gather(
            client.async_refresh_session(force=False),
            client.async_refresh_session(force=False),
        )
        self.assertEqual(t1.access_token, "jwt-refreshed")
        self.assertEqual(t2.access_token, "jwt-refreshed")
        self.assertEqual(len(session.calls), 1)

    async def test_permission_and_not_found_errors(self) -> None:
        session = _FakeSession(
            [
                _FakeResponse(403, {"message": "Forbidden"}),
                _FakeResponse(404, {"message": "Not found"}),
            ]
        )
        client = api.GoAccessClient(
            session=session,  # type: ignore[arg-type]
            refresh_token="rt",
            access_token="jwt",
            expires_at=time.time() + 3600,
            community_id="1",
        )
        with self.assertRaises(api.GoAccessPermissionError):
            await client.async_get_households()
        with self.assertRaises(api.GoAccessNotFoundError):
            await client.async_get_homewatch()

    async def test_double_wrapped_supabase_and_paginated_responses(self) -> None:
        session = _FakeSession(
            [
                # Double-wrapped Supabase response for user (resident has no user.community_id)
                _FakeResponse(
                    200,
                    {
                        "status": "success",
                        "data": {
                            "data": {"id": "u-res", "resident_id": "r-1", "role": "resident"},
                            "error": None,
                        },
                    },
                ),
                # Double-wrapped Supabase response for resident
                _FakeResponse(
                    200,
                    {
                        "status": "success",
                        "data": {
                            "data": {
                                "id": "r-1",
                                "default_household_id": 200,
                                "household_info": [
                                    {"id": 100, "community_id": 11, "address": "100 Oak"},
                                    {"id": 200, "community_id": 22, "address": "200 Pine"},
                                ],
                            },
                            "error": None,
                        },
                    },
                ),
                # Double-wrapped community
                _FakeResponse(
                    200,
                    {
                        "status": "success",
                        "data": {"data": {"id": 22, "name": "Pine Estates"}, "error": None},
                    },
                ),
                # Single-wrapped resident gates list
                _FakeResponse(
                    200,
                    {"status": "success", "data": [{"id": "g1", "name": "West Gate"}]},
                ),
                # Paginated household access logs
                _FakeResponse(
                    200,
                    {
                        "status": "success",
                        "data": {"data": [{"id": 501, "status": "granted"}], "total_items": 1},
                    },
                ),
            ]
        )
        client = api.GoAccessClient(
            session=session,  # type: ignore[arg-type]
            refresh_token="rt",
            access_token="jwt",
            expires_at=time.time() + 3600,
        )
        user = await client.async_get_user("u-res")
        self.assertEqual(user["resident_id"], "r-1")
        resident = await client.async_get_resident("u-res")
        cid = models.resolve_community_id(user, resident)
        self.assertEqual(cid, "22")
        client.community_id = cid

        community = await client.async_get_community(cid)
        self.assertEqual(community["name"], "Pine Estates")

        gates = await client.async_get_resident_gates(cid)
        self.assertEqual(gates, [{"id": "g1", "name": "West Gate"}])

        logs = await client.async_get_household_access_logs("200")
        self.assertEqual(logs["total_items"], 1)
        self.assertEqual(logs["data"], [{"id": 501, "status": "granted"}])
        log_url = session.calls[4]["url"]
        self.assertIn("api/v1/access_logs/household/200?", log_url)
        self.assertNotIn("/resident", log_url)
        self.assertIn("include_total=1", log_url)

    async def test_transient_503_retries_get_and_refresh_only(self) -> None:
        session = _FakeSession(
            [
                _FakeResponse(503, {"message": "Service Unavailable"}),
                _FakeResponse(200, {"data": [{"id": "v1"}]}),
                _FakeResponse(503, {"message": "Service Unavailable"}),
            ]
        )
        client = api.GoAccessClient(
            session=session,  # type: ignore[arg-type]
            refresh_token="rt",
            access_token="jwt",
            expires_at=time.time() + 3600,
            community_id="1",
        )
        client._retry_delay = 0.0

        visitors = await client.async_get_visitors()
        self.assertEqual(visitors, [{"id": "v1"}])
        self.assertEqual(len(session.calls), 2)

        with self.assertRaises(api.GoAccessConnectionError):
            await client.async_create_visitor({"name": "No Retry"})
        self.assertEqual(len(session.calls), 3)

    async def test_transient_503_retries_token_refresh(self) -> None:
        session = _FakeSession(
            [
                _FakeResponse(503, {"message": "Upstream error"}),
                _FakeResponse(
                    200,
                    {
                        "access_token": "jwt-ok",
                        "refresh_token": "rt-ok",
                        "expires_in": 3600,
                        "user": {"id": "u1"},
                    },
                ),
            ]
        )
        client = api.GoAccessClient(
            session=session,  # type: ignore[arg-type]
            refresh_token="rt-old",
            access_token=None,
            expires_at=0.0,
        )
        client._retry_delay = 0.0
        token = await client.async_refresh_session(force=True)
        self.assertEqual(token.access_token, "jwt-ok")
        self.assertEqual(len(session.calls), 2)

    async def test_get_resident_directory(self) -> None:
        session = _FakeSession(
            [
                _FakeResponse(
                    200,
                    {"data": [{"id": "r1", "name": "Alice Smith", "address": "101 Oak"}]},
                )
            ]
        )
        client = api.GoAccessClient(
            session=session,  # type: ignore[arg-type]
            refresh_token="rt",
            access_token="jwt",
            expires_at=time.time() + 3600,
            community_id="51",
        )
        residents = await client.async_get_resident_directory()
        self.assertEqual(len(residents), 1)
        self.assertEqual(residents[0]["name"], "Alice Smith")
        self.assertIn("api/v1/residents?community_id=51", session.calls[0]["url"])


class TestGoAccessModels(unittest.TestCase):
    """Test feature-gating, visitor filtering, log diffing, and calendar normalization."""

    def test_can_use_resident_amenity_control_fobs_only(self) -> None:
        now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
        community = {
            "id": 99,
            "timezone": "America/New_York",
            "features": {
                "enable_resident_amenity_control": True,
                "enable_resident_amenity_control_fobs_only": True,
            },
        }
        expired_resident = {
            "household_info": [
                {
                    "community_id": 99,
                    "fobs": [
                        {
                            "id": 1,
                            "archive": False,
                            "expiration_date": "2026-12-01",
                            "access_group_ids": [5],
                        }
                    ],
                }
            ]
        }
        self.assertFalse(
            models.can_use_resident_amenity_control(community, expired_resident, now)
        )

        active_resident = {
            "household_info": [
                {
                    "community_id": 99,
                    "fobs": [
                        {
                            "id": 2,
                            "archive": False,
                            "expiration_date": "2026-12-10",
                            "access_group_ids": [5],
                        }
                    ],
                }
            ]
        }
        self.assertTrue(
            models.can_use_resident_amenity_control(community, active_resident, now)
        )

    def test_build_openable_controls_combines_2n_amenity_and_pdk(self) -> None:
        user = {"id": "u1", "role": "resident", "resident_id": "r1"}
        resident = {
            "household_info": [
                {
                    "community_id": 5,
                    "vehicles": [{"id": "veh1", "access_group_ids": [10]}],
                }
            ]
        }
        community = {
            "id": 5,
            "timezone": "UTC",
            "features": {"enable_resident_amenity_control": True},
            "amenities": [
                {"id": 1, "name": "Pool Gate", "category": "pool"},
                {"id": 2, "name": "North Court", "category": "tennis"},
                {"id": 3, "name": "Staff Office", "category": "clubhouse"},
            ],
        }
        resident_gates = [{"id": 77, "name": "Main Entry"}]
        access_groups = [{"id": 10, "rules": [{"devices": [501, 502]}]}]
        access_group_devices = [
            {"id": 501, "pdk_device_id": "pdk-501", "name": "Pedestrian Gate", "enable_resident_app_access": True},
            {"id": 502, "pdk_device_id": "pdk-502", "name": "Service Door", "enable_resident_app_access": False},
        ]

        controls = models.build_openable_controls(
            user=user,
            resident=resident,
            community=community,
            resident_gates=resident_gates,
            access_groups=access_groups,
            access_group_devices=access_group_devices,
        )
        self.assertIn("2n:77", controls)
        self.assertIn("amenity:1", controls)
        self.assertIn("amenity:2", controls)
        self.assertEqual(controls["amenity:2"].name, "Court (North Court)")
        # Residents cannot open clubhouse amenities or PDK devices lacking enable_resident_app_access
        self.assertNotIn("amenity:3", controls)
        self.assertIn("pdk:501", controls)
        self.assertNotIn("pdk:502", controls)

    def test_filter_active_visitors(self) -> None:
        now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
        visitors = [
            {"id": 1, "name": "Permanent", "archive": False, "end_date": None},
            {"id": 2, "name": "Active Temp", "archive": False, "end_date": "2026-12-05T00:00:00Z"},
            {"id": 3, "name": "Expired", "archive": False, "end_date": "2026-12-01T00:00:00Z"},
            {"id": 4, "name": "Archived", "archive": True, "end_date": None},
            {"id": 5, "name": "Banned", "archive": False, "ban_scope": "household"},
        ]
        active = models.filter_active_visitors(visitors, now)
        self.assertEqual([v["id"] for v in active], [1, 2])

    def test_homewatch_active_and_unread_payments(self) -> None:
        now = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
        entries = [
            {"id": 1, "archive": True, "start_date": "2026-12-01", "end_date": "2026-12-10"},
            {"id": 2, "archive": False, "start_date": "2026-12-01", "end_date": "2026-12-05"},
        ]
        self.assertTrue(models.is_homewatch_active(entries, "America/New_York", now))
        self.assertFalse(
            models.is_homewatch_active(
                entries,
                "America/New_York",
                now + timedelta(days=10),
            )
        )
        self.assertTrue(models.has_unread_payment_notifications([{"id": 1, "unread": True}]))
        self.assertFalse(models.has_unread_payment_notifications([{"id": 1, "unread": False}]))

    def test_diff_and_classify_access_logs(self) -> None:
        seen = {"100"}
        rows = [
            {"id": 102, "status": "denied", "guest_name": "Unknown"},
            {"id": 101, "status": "granted", "guest_name": "Jane Doe", "gate_name": "South Gate"},
            {"id": 100, "status": "granted", "resident_name": "Owner"},
        ]
        new_rows = models.diff_new_access_logs(seen, rows)
        # Oldest unseen first
        self.assertEqual([r["id"] for r in new_rows], [101, 102])
        self.assertEqual(models.classify_access_log_event(new_rows[0]), "visitor_entry")
        self.assertEqual(models.classify_access_log_event(new_rows[1]), "access_denied")
        self.assertEqual(
            models.classify_access_log_event({"id": 103, "amenity_name": "Tennis"}),
            "amenity_access",
        )

    def test_normalize_calendar_items_all_day_and_timed(self) -> None:
        items = models.normalize_calendar_items(
            calendar_events=[
                {
                    "id": "c1",
                    "title": "Board Meeting",
                    "start_date": "2026-12-15",
                    "end_date": "2026-12-15",
                }
            ],
            amenity_bookings=[
                {
                    "id": "b1",
                    "amenity_name": "Court 1",
                    "start_time": "2026-12-10T14:00:00Z",
                    "end_time": "2026-12-10T15:00:00Z",
                },
                {
                    "id": "b2",
                    "amenity_name": "Cancelled",
                    "status": "cancelled",
                    "start_time": "2026-12-11T14:00:00Z",
                },
            ],
            household_events=[
                {
                    "id": "h1",
                    "name": "Dinner Party",
                    "start_date": "2026-12-12T18:00:00-05:00",
                    "end_date": "2026-12-12T22:00:00-05:00",
                }
            ],
            tz_name="America/New_York",
        )
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["uid"], "booking:b1")
        self.assertEqual(items[1]["uid"], "hhevent:h1")
        self.assertEqual(items[2]["uid"], "cal:c1")
        # All-day event preserves date and extends end by +1 day
        self.assertEqual(items[2]["start"], date(2026, 12, 15))
        self.assertEqual(items[2]["end"], date(2026, 12, 16))

    def test_resolve_community_id_variants(self) -> None:
        # Resident prefers selected -> default_household_id -> first household -> user.community_id
        user = {"id": "u1", "role": "resident", "resident_id": "r1", "community_id": 99}
        resident = {
            "default_household_id": 20,
            "household_info": [
                {"id": 10, "community_id": 101},
                {"id": 20, "community_id": 202},
            ],
        }
        self.assertEqual(models.resolve_community_id(user, resident), "202")
        self.assertEqual(models.resolve_community_id(user, resident, "10"), "101")
        # Admin uses user.community_id directly
        admin = {"id": "a1", "role": "admin", "community_id": 55}
        self.assertEqual(models.resolve_community_id(admin, resident), "55")

    def test_extract_and_classify_real_visitor_and_pdk_logs(self) -> None:
        visitor_gate_log = {
            "id": 9001,
            "visitor_id": 44,
            "user_name": "Jane Doe",
            "vendor_v2_name": "Acme Pool Service",
            "gate_name": "Main Gate",
            "accessor_type": "Vendor",
            "vehicle": {"plate": "ABC1234"},
            "created_at": "2026-12-04T16:15:00Z",
            "status": "granted",
        }
        v_fields = models.extract_access_log_fields(visitor_gate_log)
        self.assertEqual(v_fields["person"], "Jane Doe")
        self.assertEqual(v_fields["company"], "Acme Pool Service")
        self.assertEqual(v_fields["gate"], "Main Gate")
        self.assertEqual(v_fields["plate"], "ABC1234")
        self.assertEqual(v_fields["timestamp"], "2026-12-04T16:15:00Z")
        self.assertEqual(models.classify_access_log_event(visitor_gate_log), "visitor_entry")

        pdk_resident_log = {
            "id": "pdk-77ebe1c7-150d-4f90-8500-8feb07e65ed3",
            "date_time": "2026-12-04T01:30:51.111Z",
            "person": "Alexa White",
            "vehicle": None,
            "device_name": "Fitness Court",
            "status": "Access",
            "created_by": "PDK",
        }
        r_fields = models.extract_access_log_fields(pdk_resident_log)
        self.assertEqual(r_fields["person"], "Alexa White")
        self.assertEqual(r_fields["gate"], "Fitness Court")
        self.assertEqual(r_fields["timestamp"], "2026-12-04T01:30:51.111Z")
        self.assertEqual(models.classify_access_log_event(pdk_resident_log), "resident_entry")

    def test_merge_access_logs_dedup_and_sort(self) -> None:
        visitor_rows = [
            {"id": 10, "user_name": "Older Guest", "created_at": "2026-12-04T10:00:00Z"},
            {"id": 12, "user_name": "Newest Guest", "created_at": "2026-12-04T18:00:00Z"},
        ]
        resident_rows = [
            {"id": "pdk-1", "person": "Resident A", "date_time": "2026-12-04T14:00:00Z"},
            {"id": 12, "user_name": "Duplicate"},
        ]
        merged = models.merge_access_logs(visitor_rows, resident_rows, limit=10)
        self.assertEqual([r["id"] for r in merged], [12, "pdk-1", 10])
        self.assertEqual(merged[0]["_source"], "household")
        self.assertEqual(merged[1]["_source"], "resident_device")
        self.assertEqual(models.classify_access_log_event(merged[0]), "visitor_entry")
        self.assertEqual(models.classify_access_log_event(merged[1]), "resident_entry")

    def test_sanitize_access_log_summary_strips_pii(self) -> None:
        raw_log = {
            "id": "9152626",
            "created_at": "2026-12-05T22:46:56.365Z",
            "user_name": "Speed X Delivery ",
            "driver_name": "THOMAS ANTHONY RUSSO",
            "vehicle": "FFRA05",
            "access_type": "manual",
            "accessor_type": "Vendor",
            "status": "granted",
            "gate_name": "South Gate",
            "visitor_id": "738ffa4f-d94c-47e0-8d2b-8657e602d317",
            "driver_license": "R200821601870",
            "dl_info": {
                "name": "THOMAS ANTHONY RUSSO",
                "address": "501 THREE ISLANDS BLVD",
                "dateOfBirth": "05/27/1960",
                "driverLicense": "R200821601870",
            },
            "photos": [{"cameraUrl": "https://96.91.118.114/public/image/test.jpg"}],
            "_source": "household",
        }
        summary = models.sanitize_access_log_summary(raw_log)
        self.assertEqual(summary["person"], "Speed X Delivery")
        self.assertEqual(summary["driver_name"], "THOMAS ANTHONY RUSSO")
        self.assertEqual(summary["gate"], "South Gate")
        self.assertEqual(summary["plate"], "FFRA05")
        self.assertEqual(summary["event_type"], "visitor_entry")
        self.assertTrue(summary["has_photo"])
        self.assertNotIn("dl_info", summary)
        self.assertNotIn("driver_license", summary)
        self.assertNotIn("photos", summary)

        compact = models.sanitize_access_log_summary(raw_log, compact=True)
        self.assertEqual(compact["person"], "Speed X Delivery")
        self.assertNotIn("company", compact)
        self.assertNotIn("visitor_id", compact)
        self.assertNotIn("has_photo", compact)
        self.assertNotIn("source", compact)

    def test_diff_new_access_logs_high_water_and_max_age_guard(self) -> None:
        now = datetime(2026, 12, 6, 19, 30, 0, tzinfo=UTC)
        high_water = datetime(2026, 12, 6, 19, 25, 0, tzinfo=UTC)
        seen = {"current-1"}
        rows = [
            {"id": "new-2", "created_at": "2026-12-06T19:29:45Z"},
            {"id": "new-1", "created_at": "2026-12-06T19:26:10Z"},
            {"id": "current-1", "created_at": "2026-12-06T19:25:00Z"},
            # Ancient unseen row that would previously fire if pagination shifted
            {"id": "pdk-old", "date_time": "2026-11-20T10:54:08.172Z"},
        ]
        new_rows = models.diff_new_access_logs(
            seen,
            rows,
            high_water_ts=high_water,
            now=now,
            max_age=timedelta(minutes=15),
        )
        self.assertEqual([r["id"] for r in new_rows], ["new-1", "new-2"])

    def test_latest_log_timestamp(self) -> None:
        rows = [
            {"id": 1, "date_time": "2026-12-04T01:30:51.111Z"},
            {"id": 2, "created_at": "2026-12-05T22:46:56.365Z"},
        ]
        self.assertEqual(
            models.latest_log_timestamp(rows),
            datetime(2026, 12, 5, 22, 46, 56, 365000, tzinfo=UTC),
        )
        self.assertIsNone(models.latest_log_timestamp([]))


if __name__ == "__main__":
    unittest.main()
