"""Image platform for Uconnect integration."""

from __future__ import annotations

import hashlib
import io
import logging
from pathlib import Path

import aiohttp
from homeassistant.components.image import ImageEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util
from PIL import Image
from py_uconnect import APIError, UconnectError, Vehicle

from .const import DOMAIN
from .coordinator import UconnectConfigEntry, UconnectDataUpdateCoordinator
from .entity import UconnectEntity
from .ssdp.coordinator import SsdpDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

CACHE_DIR = ".storage/uconnect"

# The image CDNs are fronted by Akamai, which rejects some User-Agents with a
# 403: the Ram one blocks non-browser agents (#116), the Fiat one blocks the
# browser agent (#127). Each set of headers is tried until one is accepted,
# the empty one sending the default Home Assistant User-Agent.
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "image/avif,image/webp,image/png,image/*,*/*",
}
FETCH_HEADERS: tuple[dict[str, str], ...] = (BROWSER_HEADERS, {})

# The pictures are a few hundred kilobytes. Larger ones are refused rather
# than held in memory: the URL and what it serves are not under our control
MAX_IMAGE_BYTES = 10 * 1024 * 1024
# A small file can unpack to a huge picture, this many pixels are decoded
MAX_IMAGE_PIXELS = 16_000_000
# Pillow reads more formats than the CDNs serve, EPS among them, which it
# hands to Ghostscript. AVIF last: a Pillow without it raises KeyError once
# it gets to that name
MARKER_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "AVIF")


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: UconnectConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Uconnect image entities."""
    if isinstance(config_entry.runtime_data, SsdpDataUpdateCoordinator):
        # Nothing of this platform for the vehicles of SSDP brands
        return

    coordinator = config_entry.runtime_data

    entities = []
    for vehicle in coordinator.client.vehicles.values():
        # The cache files are named after the VIN, which comes from the API:
        # it must not be able to name a file elsewhere
        vin = vehicle.vin
        if not isinstance(vin, str) or not (vin.isascii() and vin.isalnum()):
            _LOGGER.warning("No image for a vehicle with an unexpected VIN")
            continue

        image_url = vehicle.image_url or await _async_fetch_image_url(
            coordinator, vehicle.vin
        )

        if image_url:
            entities.append(UconnectVehicleImage(coordinator, vehicle, hass, image_url))
            entities.append(UconnectMarkerImage(coordinator, vehicle, hass, image_url))

    async_add_entities(entities)


async def _async_fetch_image_url(
    coordinator: UconnectDataUpdateCoordinator, vin: str
) -> str | None:
    """Get the image URL from the dedicated image API endpoint."""

    try:
        result = await coordinator.client.api.get_vehicle_image(vin)
    except APIError as err:
        if err.status in (400, 404):
            _LOGGER.debug("Vehicle image unavailable for %s: HTTP %s", vin, err.status)
        else:
            _LOGGER.error("Error getting the vehicle image for %s: %s", vin, err)
        return None
    except UconnectError as err:
        _LOGGER.error("Error getting the vehicle image for %s: %s", vin, err)
        return None

    _LOGGER.debug("get_vehicle_image response for %s: %s", vin, result)

    items = result.get("items")
    if isinstance(items, list) and items and isinstance(items[0], dict):
        url = items[0].get("preciseImageURL")
        return url if isinstance(url, str) and url else None

    return None


class UconnectVehicleImage(UconnectEntity, ImageEntity):
    """Representation of a Uconnect vehicle image."""

    def __init__(
        self,
        coordinator: UconnectDataUpdateCoordinator,
        vehicle: Vehicle,
        hass: HomeAssistant,
        image_url: str,
    ) -> None:
        """Initialize the image entity."""
        UconnectEntity.__init__(self, coordinator, vehicle)
        ImageEntity.__init__(self, hass)
        self._attr_unique_id = f"{DOMAIN}_{vehicle.vin}_image"
        self._attr_translation_key = "image"
        self._attr_icon = "mdi:car"
        self._image_url = image_url
        cache_dir = Path(hass.config.path(CACHE_DIR))
        self._cache_path = cache_dir / f"{vehicle.vin}.img"
        self._url_path = cache_dir / f"{vehicle.vin}.url"
        self._cached_url: str | None = None

    async def async_added_to_hass(self) -> None:
        """Restore cached image state on startup."""
        await super().async_added_to_hass()
        cached_url = await self.hass.async_add_executor_job(self._read_cached_url)
        if cached_url and cached_url == self._image_url:
            self._cached_url = cached_url
        self._attr_image_last_updated = dt_util.utcnow()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Invalidate cache when image URL changes."""
        url = self._image_url
        if url and self._cached_url and url != self._cached_url:
            self._attr_image_last_updated = dt_util.utcnow()
        super()._handle_coordinator_update()

    async def async_image(self) -> bytes | None:
        """Return vehicle image bytes, downloading and caching as needed."""
        url = self._image_url
        if not url:
            return None

        # Serve from disk cache if URL matches
        if url == self._cached_url:
            data = await self.hass.async_add_executor_job(self._read_cache)
            if data is not None:
                return data

        # Download and cache
        data = await self._fetch_image(url)
        if data is not None:
            await self.hass.async_add_executor_job(self._write_cache, data, url)
            self._cached_url = url
            return data

        # Fall back to stale cache on download failure
        return await self.hass.async_add_executor_job(self._read_cache)

    async def _fetch_image(self, url: str) -> bytes | None:
        """Download image from URL."""
        try:
            session = async_get_clientsession(self.hass)
            for headers in FETCH_HEADERS:
                async with session.get(
                    url, headers=headers, timeout=aiohttp.ClientTimeout(total=30)
                ) as resp:
                    if resp.status == 403:
                        _LOGGER.debug(
                            "Vehicle image rejected with HTTP 403 for User-Agent %s",
                            headers.get("User-Agent", "default"),
                        )
                        continue
                    if resp.status != 200:
                        _LOGGER.warning(
                            "Failed to fetch vehicle image: HTTP %s", resp.status
                        )
                        return None
                    data = await self._read_limited(resp)
                    if data is None:
                        _LOGGER.warning(
                            "Vehicle image larger than %d bytes, not fetched",
                            MAX_IMAGE_BYTES,
                        )
                        return None
                    # Missing headers are reported as application/octet-stream
                    if resp.content_type.startswith("image/"):
                        self._attr_content_type = resp.content_type
                    return data
        except Exception:
            _LOGGER.exception("Error fetching vehicle image")
            return None

        _LOGGER.warning("Failed to fetch vehicle image: HTTP 403")
        return None

    @staticmethod
    async def _read_limited(resp: aiohttp.ClientResponse) -> bytes | None:
        """Read the body, None if it is larger than MAX_IMAGE_BYTES."""
        chunks: list[bytes] = []
        size = 0
        async for chunk in resp.content.iter_chunked(64 * 1024):
            size += len(chunk)
            if size > MAX_IMAGE_BYTES:
                return None
            chunks.append(chunk)
        return b"".join(chunks)

    def _read_cache(self) -> bytes | None:
        """Read cached image from disk, None if it is larger than
        MAX_IMAGE_BYTES: earlier versions kept a picture of any size."""
        if not self._cache_path.is_file():
            return None
        with self._cache_path.open("rb") as f:
            data = f.read(MAX_IMAGE_BYTES + 1)
        return data if len(data) <= MAX_IMAGE_BYTES else None

    def _read_cached_url(self) -> str | None:
        """Read the URL of the cached image."""
        if self._url_path.is_file():
            return self._url_path.read_text().strip()
        return None

    def _write_cache(self, data: bytes, url: str) -> None:
        """Write image and its source URL to disk."""
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._cache_path.write_bytes(data)
        self._url_path.write_text(url)


# Size of the square marker picture, in pixels
MARKER_SIZE = 256
# Alpha below this is shadow or anti-aliasing, not the car
MARKER_ALPHA_FLOOR = 24


def square_marker(data: bytes) -> bytes:
    """The vehicle picture made square for map markers.

    Maps crop entity pictures to a square: the car, wider than tall, lost its
    front and back. The car is cut to its outline, then set on a transparent
    square, wheels at the bottom so it stands right above the marker's tip.
    """
    with Image.open(io.BytesIO(data), formats=MARKER_FORMATS) as source:
        if source.width * source.height > MAX_IMAGE_PIXELS:
            raise ValueError(f"picture of {source.width} x {source.height} pixels")
        img = source.convert("RGBA")
    bbox = (
        img.getchannel("A")
        .point(lambda a: 255 if a > MARKER_ALPHA_FLOOR else 0)
        .getbbox()
    )
    if bbox:
        img = img.crop(bbox)
    # Before the square is made: its side is the car's longest, a thin
    # picture within the pixel limit would still make a huge one
    img.thumbnail((MARKER_SIZE, MARKER_SIZE), Image.Resampling.LANCZOS)
    side = max(img.size)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.alpha_composite(img, ((side - img.width) // 2, side - img.height))
    out = io.BytesIO()
    canvas.save(out, "PNG", optimize=True)
    return out.getvalue()


class UconnectMarkerImage(UconnectVehicleImage):
    """The vehicle picture made square, the location's marker on maps."""

    _attr_entity_registry_visible_default = False

    def __init__(
        self,
        coordinator: UconnectDataUpdateCoordinator,
        vehicle: Vehicle,
        hass: HomeAssistant,
        image_url: str,
    ) -> None:
        """Initialize the marker image entity."""
        super().__init__(coordinator, vehicle, hass, image_url)
        self._attr_unique_id = f"{DOMAIN}_{vehicle.vin}_marker"
        self._attr_translation_key = "marker"
        self._attr_icon = "mdi:map-marker"
        self._attr_content_type = "image/png"
        self._marker: tuple[str, bytes] | None = None

    async def async_image(self) -> bytes | None:
        """Return the square marker, made again when the picture changes."""
        data = await super().async_image()
        if data is None:
            return None
        # super() may have taken the content type the CDN announced
        self._attr_content_type = "image/png"
        digest = hashlib.sha256(data).hexdigest()
        if self._marker is None or self._marker[0] != digest:
            try:
                marker = await self.hass.async_add_executor_job(square_marker, data)
            except Exception as err:
                # Pillow raises errors of many kinds on a picture it cannot read
                _LOGGER.warning("Cannot make the map marker picture: %s", err)
                return None
            self._marker = (digest, marker)
        return self._marker[1]
