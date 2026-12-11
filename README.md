# GoAccess for Home Assistant

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=itanne99&repository=goaccess&category=integration)

Home Assistant custom integration for **GoAccess** (`com.goaccesscontrol.adminapp2` / `app.goaccesscontrol.com`) — community gate access control, visitor pass management, access logs, homewatch, safelists, amenity bookings, and community calendars.

## Features

- **Flexible Authentication**: Sign in with **Email & Password** or **Email One-Time Code (OTP)**, with automatic refresh-token rotation and Home Assistant re-authentication support.
- **Multi-Household Support**: Automatically discovers your community and lets you select one or more households.
- **Remote Gate & Amenity Control**: Creates `button` entities for remotely openable 2N gates, community amenities, and authorized PDK devices (plus the `goaccess.open_gate` service).
- **Visitor & Safelist Management**: Monitor active visitors (`sensor`) and create, update, revoke, or fetch shareable QR pass links via Home Assistant services.
- **Access Log Events**: Fires Home Assistant `event` entities (`visitor_entry`, `resident_entry`, `amenity_access`, `access_denied`) and bus events (`goaccess_access_event`) whenever a guest or resident checks in.
- **Household & Community Entities**:
  - **Sensors**: Active Visitors, Last Access, Vehicles, Household Events, Safelist Entries, Pets, Unpaid Citations, Resident Digital Pass, Open Service Requests, Community Posts, Amenity Bookings, Onsite Vehicles (admin).
  - **Binary Sensors**: Homewatch (Out-of-Town) Active, Unread Payment Notices, Intercom Eligible.
  - **Switches**: Guest Arrival Notification preferences (Email, SMS, Push).
  - **Calendar**: Unified calendar for community events, amenity bookings, and household events.

## Installation

### HACS (Recommended)
1. In Home Assistant, open **HACS** -> **Integrations** -> menu (`⋮`) -> **Custom repositories**.
2. Add this repository URL with category **Integration**.
3. Search for **GoAccess** and click **Download**.
4. Restart Home Assistant.

### Manual
1. Copy `custom_components/goaccess` into your Home Assistant `config/custom_components/goaccess` directory.
2. Restart Home Assistant.

## Configuration

1. Go to **Settings** -> **Devices & services** -> **Add integration**.
2. Search for **GoAccess**.
3. Choose **Email & Password** or **Email One-Time Code** and follow the prompts.
4. If your account has multiple households, select which ones to import.

### Options
In the integration's **Configure** dialog you can adjust:
- **Polling interval** (`15`–`3600` seconds, default `60`).
- **Poll household access logs & fire entry events** (default `true`).
- **Poll community calendar, bookings, posts, and service requests** (default `true`).

## Services (Actions)

- `goaccess.open_gate`: Open a gate, amenity, or PDK device by `control_id` or `name`.
- `goaccess.add_visitor`: Create a temporary, permanent, or annual visitor pass (returns the visitor record and `pass_url`).
- `goaccess.update_visitor`: Modify an existing visitor pass.
- `goaccess.remove_visitor`: Archive/revoke a visitor pass.
- `goaccess.get_visitor_pass`: Retrieve the public pass URL (`https://app.goaccesscontrol.com/access/<id>`) and metadata.
- `goaccess.add_safelist`: Add a single-day safelist guest/delivery entry.
- `goaccess.add_household_event`: Create a household event.
- `goaccess.upload_event_visitors`: Bulk-add guests to a household event.
- `goaccess.create_service_request`: Submit a community maintenance/service request.
- `goaccess.create_homewatch`: Register an out-of-town / homewatch notice.
- `goaccess.book_amenity`: Book an amenity time slot.
- `goaccess.get_access_logs`: Fetch paginated household access logs (response action).
- `goaccess.refresh`: Trigger an immediate poll.

### Example Automation: Notify on Guest Arrival
```yaml
alias: "Notify when GoAccess guest arrives"
trigger:
  - platform: state
    entity_id: event.123_main_st_access_activity
    attribute: event_type
    to: "visitor_entry"
action:
  - action: notify.mobile_app_phone
    data:
      title: "Guest Arrived"
      message: >
        {{ state_attr('event.123_main_st_access_activity', 'guest_name') or 'A guest' }}
        checked in at {{ state_attr('event.123_main_st_access_activity', 'gate_name') or 'the gate' }}.
```

### Example: Create a Weekend Guest Pass
```yaml
action: goaccess.add_visitor
data:
  name: "Alex Smith"
  validity: "Temporary"
  start_date: "2026-12-05T09:00:00"
  end_date: "2026-12-06T22:00:00"
  license_plate: "XYZ9876"
```

## Notes
- Available entities depend on the features enabled by your HOA/community in GoAccess (e.g., remote gate opening, safelists, homewatch, service requests, calendar, pets). Disabled features are automatically skipped.
- Remote gate opening requires `enable_resident_amenity_control` (or admin access) in your community's GoAccess settings.
