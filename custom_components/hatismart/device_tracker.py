"""Thực thể "Ai ở nhà" (1.30): device_tracker.hs_<tên> = home / not_home cho từng người đã bật chia sẻ trong app."""
from __future__ import annotations

from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from . import vi_tri


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    vt = await vi_tri.async_setup(hass)
    co: dict[str, HsTracker] = {}

    @callback
    def them(k: str) -> None:
        if k in co and co[k].hass is None:
            co.pop(k)             # đã bị xoá trước đó → thêm lại được
        if k in co or k not in vt.data["nguoi"]:
            return
        co[k] = HsTracker(vt, k)
        async_add_entities([co[k]])

    for k in list(vt.data["nguoi"]):
        them(k)
    entry.async_on_unload(async_dispatcher_connect(hass, vi_tri.SIGNAL_MOI, them))


class HsTracker(TrackerEntity):
    _attr_should_poll = False
    _attr_icon = "mdi:home-account"

    def __init__(self, vt: vi_tri.ViTri, k: str):
        self.vt, self.k = vt, k
        p = vt.data["nguoi"][k]
        self._attr_unique_id = f"vi_tri_{k}"
        self._attr_name = f"HS {p['ten']}"
        self.entity_id = f"device_tracker.hs_{_slug(p['ten'])}"

    @property
    def p(self) -> dict:
        return self.vt.data["nguoi"].get(self.k) or {}

    @property
    def source_type(self) -> SourceType:
        return SourceType.GPS

    @property
    def location_name(self) -> str | None:
        return self.p.get("trang_thai")

    @property
    def latitude(self) -> float | None:
        return None

    @property
    def longitude(self) -> float | None:
        return None

    @property
    def available(self) -> bool:
        return bool(self.p.get("chia_se"))

    @property
    def extra_state_attributes(self) -> dict:
        return {"thiet_bi": self.p.get("thiet_bi", ""), "tu_luc": self.p.get("luc"), "nguon": "hatismart"}

    async def async_added_to_hass(self) -> None:
        @callback
        def doi(k: str) -> None:
            if k == self.k:
                self.async_write_ha_state()
        self.async_on_remove(async_dispatcher_connect(self.hass, vi_tri.SIGNAL_DOI, doi))
        if self.entity_id:
            self.hass.async_create_task(self.vt.gan_person(self.k, self.entity_id))


def _slug(s: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKD", s.replace("đ", "d").replace("Đ", "D")).encode("ascii", "ignore").decode().lower()
    return "_".join("".join(ch if ch.isalnum() else " " for ch in s).split())[:30] or "thanh_vien"
