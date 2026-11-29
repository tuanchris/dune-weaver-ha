"""Firmware update entity.

Installed version comes from /sand_status (`fw`) via the coordinator; the latest
release is checked against the firmware repo's GitHub releases on a slow, self-
paced timer (NOT the 5 s status poll — GitHub is rate-limited and this changes
rarely). Version handling mirrors the mobile app: only a strictly newer release
nags, and prereleases (`-preN`) sort below the matching release.

Installing flashes the board over the firmware's OTA route: fetch the release's
manifest.json, take the image it lists for the board, check it against the
manifest's SHA-256, then POST it to /updatefw. Two things make that safe enough
to offer from Home Assistant — the board writes the image to its *inactive* OTA
slot, so a truncated or rejected upload leaves the running firmware alone, and
the manifest names its images per MCU, so an image for a different chip is never
uploaded (if a release ever offers more than one and the table can't say which
it is, the install refuses rather than guesses).

The firmware won't flash over a running job, so an install stops the pattern
first — which also cancels an active playlist.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from datetime import timedelta
from typing import Any

from aiohttp import ClientError
from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from .api import DuneWeaverError
from .coordinator import DuneWeaverConfigEntry, DuneWeaverCoordinator
from .entity import DuneWeaverEntity

_FIRMWARE_REPO = "tuanchris/dune-weaver-firmware"
_LATEST_RELEASE_URL = (
    f"https://api.github.com/repos/{_FIRMWARE_REPO}/releases/latest"
)
_RELEASES_URL = f"https://github.com/{_FIRMWARE_REPO}/releases"
_CHECK_INTERVAL = timedelta(hours=6)
_FETCH_TIMEOUT = 15
# Pulling ~1.7 MB from GitHub.
_DOWNLOAD_TIMEOUT = 180
# How long to wait for the board to reach Idle after we stop a running pattern,
# and how often to re-ask /updatefw whether it will take an image yet.
_STOP_SETTLE_TIMEOUT = 60
_PROBE_INTERVAL = 2
# The board reboots ~1 s after answering "ok", then rejoins WiFi (~10-30 s).
_REBOOT_TIMEOUT = 180
_REBOOT_POLL_INTERVAL = 5

# git-describe-shaped: "v0.1.2", "v0.1.2-pre1", "v0.1.2 (main-abc1234-dirty)".
_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:-pre(\d+))?")


def _parse_version(value: str | None) -> tuple[int, int, int, float] | None:
    """Sort key [major, minor, patch, pre]; a full release outranks its -preN."""
    if not value:
        return None
    match = _VERSION_RE.search(value)
    if not match:
        return None
    pre = int(match.group(4)) if match.group(4) is not None else float("inf")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)), pre)


def _canonical(value: str | None) -> str | None:
    """Normalize to 'vMAJOR.MINOR.PATCH[-preN]' (drops the git hash suffix)."""
    if not value:
        return None
    match = _VERSION_RE.search(value)
    if not match:
        return None
    base = f"v{match.group(1)}.{match.group(2)}.{match.group(3)}"
    return f"{base}-pre{match.group(4)}" if match.group(4) is not None else base


def _is_newer(candidate: str | None, current: str | None) -> bool:
    """True only when candidate is strictly newer (never nag on unknowns)."""
    a = _parse_version(candidate)
    b = _parse_version(current)
    return bool(a and b and a > b)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DuneWeaverConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([DuneWeaverUpdate(entry.runtime_data)])


class DuneWeaverUpdate(DuneWeaverEntity, UpdateEntity):
    _attr_translation_key = "firmware"
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.PROGRESS
        | UpdateEntityFeature.RELEASE_NOTES
    )

    def __init__(self, coordinator: DuneWeaverCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_firmware"
        self._latest_tag: str | None = None
        self._release_notes: str | None = None
        self._attr_release_url = _RELEASES_URL
        # Release asset name -> download URL, captured from the release check so
        # an install doesn't have to re-ask GitHub which files a release ships.
        self._assets: dict[str, str] = {}

    @property
    def installed_version(self) -> str | None:
        return _canonical(self.coordinator.data.get("fw"))

    @property
    def latest_version(self) -> str | None:
        installed = self.installed_version
        if self._latest_tag and _is_newer(self._latest_tag, installed):
            return self._latest_tag
        # No newer release known -> report installed so HA shows "up to date"
        # (and never nags when the table runs a build ahead of the latest tag).
        return installed

    async def async_release_notes(self) -> str | None:
        return self._release_notes

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        await self._async_check_latest()
        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._handle_interval, _CHECK_INTERVAL
            )
        )

    @callback
    def _handle_interval(self, _now) -> None:
        self.hass.async_create_task(self._async_check_latest())

    async def _async_check_latest(self) -> None:
        """Best-effort GitHub release check; keep the last answer on failure."""
        session = async_get_clientsession(self.hass)
        try:
            async with asyncio.timeout(_FETCH_TIMEOUT):
                resp = await session.get(
                    _LATEST_RELEASE_URL,
                    headers={"Accept": "application/vnd.github+json"},
                )
                if resp.status != 200:
                    return
                data = await resp.json()
        except (TimeoutError, ClientError, ValueError):
            return
        if not isinstance(data, dict) or not (tag := data.get("tag_name")):
            return
        self._latest_tag = tag
        self._attr_release_url = data.get("html_url") or _RELEASES_URL
        self._release_notes = data.get("body") or None
        self._assets = {
            name: url
            for asset in data.get("assets") or []
            if isinstance(asset, dict)
            and (name := asset.get("name"))
            and (url := asset.get("browser_download_url"))
        }
        self.async_write_ha_state()

    # -- install ---------------------------------------------------------------

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Fetch the release image and flash it over the firmware's OTA route.

        The percentages are phase markers, not a byte count for the whole job:
        only the download can be measured (the multipart POST gives nothing back
        until the board has written the whole image).
        """
        self._async_set_progress(0)
        try:
            image = await self._async_fetch_image()
            self._async_set_progress(60)
            await self._async_wait_until_updatable()
            self._async_set_progress(70)
            if (word := await self.coordinator.client.upload_firmware(image)) != "ok":
                raise HomeAssistantError(
                    f"The table rejected the firmware image ({word})."
                )
            self._async_set_progress(90)
            await self._async_wait_for_reboot()
        except DuneWeaverError as err:
            raise HomeAssistantError(f"Firmware update failed: {err}") from err
        finally:
            self._attr_in_progress = False
            self._attr_update_percentage = None
            self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    @callback
    def _async_set_progress(self, percentage: int) -> None:
        self._attr_in_progress = True
        self._attr_update_percentage = percentage
        self.async_write_ha_state()

    async def _async_fetch_image(self) -> bytes:
        """Download the release's firmware image, verified against its manifest.

        manifest.json is the release's own index: it names one image per MCU
        (`esp32-firmware`, `esp32s3-firmware`, ...) with its size and SHA-256.
        Taking the path from there rather than assuming "firmware.bin" is what
        keeps an image for another chip from ever reaching this board — an image
        for the wrong chip is the one failure mode the inactive-slot write can't
        protect against, since it flashes cleanly and then won't boot.
        """
        if not self._assets:
            await self._async_check_latest()
        manifest = await self._async_fetch_json(_asset_url(self._assets, "manifest.json"))
        images = manifest.get("images")
        if not isinstance(images, dict):
            raise HomeAssistantError("This release has no usable manifest.json.")
        entry = _pick_firmware(images, (self.coordinator.data or {}).get("mcu"))
        path = entry.get("path")
        if not path:
            raise HomeAssistantError("The release manifest names no firmware image.")
        image = await self._async_download(_asset_url(self._assets, path))
        _verify(image, entry)
        return image

    async def _async_fetch_json(self, url: str) -> dict[str, Any]:
        session = async_get_clientsession(self.hass)
        try:
            async with asyncio.timeout(_FETCH_TIMEOUT):
                resp = await session.get(url)
                resp.raise_for_status()
                data = await resp.json(content_type=None)
        except (TimeoutError, ClientError, ValueError) as err:
            raise HomeAssistantError(f"Could not read {url}: {err}") from err
        if not isinstance(data, dict):
            raise HomeAssistantError(f"Unexpected payload from {url}.")
        return data

    async def _async_download(self, url: str) -> bytes:
        """Stream the image down, reporting real progress over the first 60%."""
        session = async_get_clientsession(self.hass)
        chunks: list[bytes] = []
        received = 0
        try:
            async with asyncio.timeout(_DOWNLOAD_TIMEOUT):
                resp = await session.get(url)
                resp.raise_for_status()
                total = resp.content_length or 0
                async for chunk in resp.content.iter_chunked(65536):
                    chunks.append(chunk)
                    received += len(chunk)
                    if total:
                        self._async_set_progress(int(received / total * 60))
        except (TimeoutError, ClientError) as err:
            raise HomeAssistantError(f"Could not download {url}: {err}") from err
        return b"".join(chunks)

    async def _async_wait_until_updatable(self) -> None:
        """Get the board into a state that accepts an image.

        The firmware refuses to flash over motion, a job, or a paused job. Stop
        the pattern (which also cancels an active playlist) and wait for it to
        settle rather than failing the install.
        """
        client = self.coordinator.client
        if await client.probe_update() == "ready":
            return
        await client.stop()
        for _ in range(_STOP_SETTLE_TIMEOUT // _PROBE_INTERVAL):
            await asyncio.sleep(_PROBE_INTERVAL)
            if await client.probe_update() == "ready":
                return
        raise HomeAssistantError(
            "The table stayed busy after being stopped, so the update was not "
            "started."
        )

    async def _async_wait_for_reboot(self) -> None:
        """Wait out the flash-and-reboot, so the entity doesn't claim success
        before the table is actually back on the new firmware."""
        flashed_from = self.coordinator.data.get("fw")
        for _ in range(_REBOOT_TIMEOUT // _REBOOT_POLL_INTERVAL):
            await asyncio.sleep(_REBOOT_POLL_INTERVAL)
            try:
                status = await self.coordinator.client.get_status()
            except DuneWeaverError:
                continue  # still rebooting / rejoining WiFi
            if status.get("fw") != flashed_from:
                return
        raise HomeAssistantError(
            "The image was flashed, but the table has not come back with the "
            "new version yet. Check the table before retrying."
        )


def _asset_url(assets: dict[str, str], name: str) -> str:
    if url := assets.get(name):
        return url
    raise HomeAssistantError(f"The release has no {name} to download.")


def _pick_firmware(images: dict[str, Any], mcu: str | None) -> dict[str, Any]:
    """The manifest entry for the table's own chip.

    Every release since the ESP32-S3 board ships `esp32-firmware` and
    `esp32s3-firmware`; the table names its chip in /sand_status (`mcu`). A
    table too old to say gets an image only from a single-chip release.
    """
    firmware = {k: v for k, v in images.items() if k.endswith("-firmware")}
    if mcu:
        if (entry := firmware.get(f"{mcu}-firmware")) is None:
            raise HomeAssistantError(
                f"This release has no firmware for this table's board ({mcu})."
            )
        return entry
    if len(firmware) != 1:
        raise HomeAssistantError(
            "This release ships firmware for several board types and the "
            "table doesn't report which one it is. Update from the mobile "
            "app or the table's web UI instead."
        )
    return next(iter(firmware.values()))


def _verify(image: bytes, entry: dict[str, Any]) -> None:
    """Check the downloaded image against the manifest before flashing it."""
    if (size := entry.get("size")) and len(image) != size:
        raise HomeAssistantError(
            f"Firmware image is {len(image)} bytes, expected {size}."
        )
    expected = (entry.get("signature") or {}).get("value")
    if expected and hashlib.sha256(image).hexdigest() != expected:
        raise HomeAssistantError("Firmware image failed its checksum.")
