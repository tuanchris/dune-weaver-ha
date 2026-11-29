<img src="custom_components/dune_weaver/brand/icon@2x.png" alt="Dune Weaver" width="110" align="right">

# Dune Weaver — Home Assistant integration

Local-polling Home Assistant integration for [Dune Weaver](https://github.com/tuanchris/dune-weaver)
kinetic sand tables running the **standalone ESP32 firmware**
(FluidNC fork, `dune-weaver-firmware`). Talks directly to the table's HTTP API —
no MQTT broker, no Raspberry Pi.

## Features

- **Auto-discovery** — tables advertise `model=dune-weaver` over mDNS and show up
  in Home Assistant automatically (manual IP entry as fallback). Tables are keyed
  by MAC, so a table that changes IP is followed automatically — see
  [When a table changes IP address](#when-a-table-changes-ip-address).
- **Light** — the table's LED ring as a proper HA light: on/off, brightness,
  RGB color (read back from the table), and all firmware effects. Uses the
  firmware's live LED path, so it works while a pattern is drawing.
- **Full LED control** — the light covers the basics; the rest of the firmware's
  LED surface is exposed as its own entities (under the device's *Configuration*
  section): **palette**, animation **speed**, the machine-state **run/idle effect**
  hooks, and every `ball`-effect parameter (**direction, alignment, glow size,
  blob & background brightness, background sub-effect**). The one thing HA's light
  platform can't model — a **secondary color** — plus any of the above in a single
  call is available through the `dune_weaver.set_led` service.
- **Sensors** — table state, pattern progress (%), current pattern, active
  playlist (with index/total/pause attributes), plus diagnostics
  (last restart reason, uptime, free memory).
- **Playback** — `select` entities to **start a pattern or playlist** from the
  table's on-card library. The lists are fetched once and cached (they can be
  large); a **Refresh library** button re-reads them on demand. An unchanged
  pattern list is revalidated by ETag, so the table answers a tiny 304. A list
  that fails to load is retried after 1 minute, backing off to 15.
- **Buttons** — Home, Stop (halts the current pattern and any active playlist),
  Pause, Resume, Skip pattern, and Refresh library.
- **Numbers** — base speed (mm/min), applied mid-pattern, plus the LED
  animation/ball parameters.
- **Update** — an `update` entity that surfaces the firmware version (`fw`),
  notifies when a newer release is available (checked against the firmware
  repo's GitHub releases every 6 h) with release notes, and **installs it**.
  See [Firmware updates](#firmware-updates) for what an install does.

State is polled from `GET /sand_status` every 5 s — a background cadence that
keeps the integration's footprint small on the table's single-client,
heap-constrained web server (the mobile app is the realtime driver). All
requests are serialized, so the integration never holds more than one connection
to the board at a time. When `/sand_status` reports heap pressure
(`heap_largest` under 20 KB — e.g. while the app's launch burst and its
`/sand_patterns` read are running), the poll backs off to 30 s and the
integration defers its own catalog/settings reads, so it stops competing for the
last few KB of heap and can't push the board into its low-memory load-shedding.
The slower-changing LED/feed settings (`GET /sand_settings`, the source for the
palette/color/speed/ball values that `/sand_status` doesn't report) and the
pattern/playlist catalogs are fetched once when heap is healthy and re-read after
each write or via the refresh button, not on every poll.

## Requirements

- A table running `dune-weaver-firmware` (the standalone MKS-DLC32/ESP32 build).
  The Raspberry Pi-based Dune Weaver host is **not** supported by this
  integration (it has its own MQTT support).
- Home Assistant 2025.1 or newer.
- Firmware newer than v0.1.7 exposes the table's MAC address (in `/sand_status`
  and the mDNS TXT record); the integration uses it as the stable device ID, so
  a table added by IP and the same table found via discovery can't create
  duplicates, and address changes are followed automatically. Older firmware
  still works, just without that dedupe — and an entry added against older
  firmware adopts the MAC on its first reload after the table is updated.

## Installation

### HACS (recommended)

1. HACS → three-dot menu → **Custom repositories**.
2. Add `https://github.com/tuanchris/dune-weaver-ha` as an **Integration**.
3. Install **Dune Weaver**, restart Home Assistant.

### Manual

Copy `custom_components/dune_weaver/` into your HA `config/custom_components/`
directory and restart.

## Setup

Discovered tables appear under **Settings → Devices & services** — just confirm.
To add one manually: **Add integration → Dune Weaver** and enter the table's IP
address (prefer the IP over `<host>.local` if mDNS is unreliable on your
network).

### Firmware updates

Pressing **Install** on the table's firmware entity flashes it over the air:

1. The release's `manifest.json` is read to find the image for the table's
   chip (`mcu` in `/sand_status`: `esp32` or `esp32s3`; every release ships
   both), and the downloaded image is checked against the size and SHA-256 the
   manifest lists for it. A release with no image for that chip is **refused**,
   and so is a multi-chip release for a table too old to report its chip: an
   image for the wrong chip is the one thing an OTA write can't recover from.
2. **A running pattern is stopped first** (which also cancels an active
   playlist). The firmware rejects an update while a job is running or paused,
   so this is what makes an install from HA possible at all; it does not resume
   afterwards.
3. The image goes to the board's *inactive* OTA slot, so a failed or truncated
   upload leaves the running firmware untouched. On success the board reboots
   and the entity waits (up to ~3 min) for it to come back reporting the new
   version.

The whole thing takes a couple of minutes on a table's single-client web server;
the entity reports progress while it runs. Tables with an API password set
(`$Sand/Password`) will refuse — this integration has no way to send the key, so
update those from the mobile app or the table's web UI.

### When a table changes IP address

The entry stores the address you set up, but the table's identity is its MAC, so
a new DHCP lease doesn't strand it. In order of what normally gets there first:

1. **mDNS** — the table re-announces its new address, Home Assistant re-fires
   discovery and the entry's host is updated (and reloaded) in place.
2. **DHCP** — the lease itself. The integration registers a `registered_devices`
   DHCP matcher, so Home Assistant's `dhcp` integration (part of
   `default_config`) matches the table's MAC against the device registry and
   updates the entry, even on networks where mDNS never reaches HA. Nothing is
   ever *added* over DHCP — a DHCP packet says nothing about whether the device
   speaks the sand-table API.
3. **Reconfigure** — for a move neither of those can see (a different subnet, a
   static IP change): **Settings → Devices & services → Dune Weaver →** the
   entry's three-dot menu **→ Reconfigure**, then enter the new address. Adding
   the integration again with the new IP does the same thing.

All of these update the existing entry, so entity IDs, history and automations
survive the move. The reconfigure step refuses an address that answers with a
*different* table's MAC, so an entry can't be silently re-pointed at another
table.

Automations can also start playback with the `dune_weaver.run_pattern`
(path + optional `clear` mode) and `dune_weaver.run_playlist` services — handy
for passing a path that isn't in the cached list.
