"""Hẹn giờ của quản gia: "30 giây nữa bật đèn S3 rồi 30 giây sau tắt", "18h bật điều hoà phòng ngủ".

Chạy trên máy chủ nhà (app đóng vẫn chạy), lưu trong kho của cầu → HA khởi động lại vẫn còn (quá giờ khi đang tắt
máy thì chạy bù nếu trễ dưới 10 phút, trễ hơn thì bỏ). App đã đổi lệnh của trợ lý thành dịch vụ HA và kiểm quyền thiết bị
của người dùng; cầu kiểm thêm: chỉ các miền điều khiển thông thường, không mở khoá / tắt báo động, tối đa 7 ngày, 50 lệnh chờ.

POST   /api/hatismart/hen-gio   {"buoc": [{"giay": 30, "domain", "service", "data": {"entity_id": …}, "nhan": "bật Đèn S3"}]}
GET    /api/hatismart/hen-gio   → lệnh đang chờ (của mọi người; quản trị và người tạo được huỷ)
DELETE /api/hatismart/hen-gio?id=<mã> | ?id=all
"""
from __future__ import annotations

import logging
import secrets
import time
from datetime import datetime, timezone

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
KEY = f"{DOMAIN}_hen_gio"
MAX_GIAY = 7 * 86400
MAX_CHO = 50
TRE_TOI_DA = 600
MIEN = {"wiim", "linkplay", "light", "switch", "fan", "climate", "cover", "media_player", "scene", "script", "input_boolean", "humidifier",
        "water_heater", "vacuum", "siren", "homeassistant"}
CAM = {("lock", "unlock"), ("lock", "open"), ("alarm_control_panel", "alarm_disarm"), ("cover", "open_cover_tilt")}


class HenGio:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.store = Store(hass, 1, f"{DOMAIN}.hen_gio")
        self.viec: dict[str, dict] = {}
        self._huy: dict[str, callable] = {}

    async def load(self) -> None:
        now = time.time()
        for v in ((await self.store.async_load()) or {}).get("viec", []):
            if v["luc"] < now - TRE_TOI_DA:
                continue
            self.viec[v["id"]] = v
            self._hen(v)

    def _save(self) -> None:
        self.store.async_delay_save(lambda: {"viec": list(self.viec.values())}, 2)

    def _hen(self, v: dict) -> None:
        luc = datetime.fromtimestamp(max(v["luc"], time.time() + 1), tz=timezone.utc)

        @callback
        def chay(_now) -> None:
            self.hass.async_create_task(self._chay(v["id"]))
        self._huy[v["id"]] = async_track_point_in_utc_time(self.hass, chay, luc)

    async def _chay(self, vid: str) -> None:
        v = self.viec.pop(vid, None)
        self._huy.pop(vid, None)
        self._save()
        if not v:
            return
        try:
            await self.hass.services.async_call(v["domain"], v["service"], v["data"], blocking=False,
                                                context=Context(user_id=v.get("user_id")))
            _LOGGER.info("Hẹn giờ: %s (%s)", v.get("nhan"), v.get("nguoi"))
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("Hẹn giờ lỗi %s: %s", v.get("nhan"), e)

    def tao(self, buoc: list, user) -> list[dict]:
        if len(self.viec) + len(buoc) > MAX_CHO:
            raise ValueError(f"đã có quá nhiều hẹn giờ đang chờ (tối đa {MAX_CHO})")
        out = []
        now = time.time()
        for b in buoc[:20]:
            dom, svc = str(b.get("domain") or ""), str(b.get("service") or "")
            data = b.get("data") if isinstance(b.get("data"), dict) else {}
            giay = float(b.get("giay") or 0)
            if dom not in MIEN or (dom, svc) in CAM or not svc.replace("_", "").isalnum():
                raise ValueError(f"không hẹn giờ được lệnh {dom}.{svc}")
            if not 0 <= giay <= MAX_GIAY:
                raise ValueError("chỉ hẹn trong vòng 7 ngày")
            if not data.get("entity_id"):
                raise ValueError("thiếu thiết bị")
            v = {"id": secrets.token_hex(4), "luc": now + giay, "domain": dom, "service": svc, "data": data,
                 "nhan": str(b.get("nhan") or f"{dom}.{svc}")[:120], "user_id": user.id if user else None,
                 "nguoi": user.name if user else ""}
            self.viec[v["id"]] = v
            self._hen(v)
            out.append(v)
        self._save()
        return out

    def huy(self, vid: str, user) -> int:
        ids = list(self.viec) if vid == "all" else [vid]
        n = 0
        for i in ids:
            v = self.viec.get(i)
            if not v or not (user and (user.is_admin or user.id == v.get("user_id"))):
                continue
            if (h := self._huy.pop(i, None)):
                h()
            self.viec.pop(i, None)
            n += 1
        self._save()
        return n

    def stop(self) -> None:
        for h in self._huy.values():
            h()
        self._huy = {}


async def async_setup(hass: HomeAssistant) -> None:
    h = HenGio(hass)
    await h.load()
    hass.data[KEY] = h


def async_unload(hass: HomeAssistant) -> None:
    h = hass.data.pop(KEY, None)
    if h:
        h.stop()


def _xem(v: dict) -> dict:
    return {"id": v["id"], "luc": v["luc"], "con_giay": max(0, int(v["luc"] - time.time())), "nhan": v["nhan"], "nguoi": v["nguoi"]}


class HenGioView(HomeAssistantView):
    url = "/api/hatismart/hen-gio"
    name = "api:hatismart:hen_gio"

    async def get(self, request):
        h = request.app["hass"].data.get(KEY)
        if not h:
            return web.json_response({"error": "cầu chưa sẵn sàng"}, status=503)
        return self.json({"viec": sorted((_xem(v) for v in h.viec.values()), key=lambda x: x["luc"])})

    async def post(self, request):
        h = request.app["hass"].data.get(KEY)
        if not h:
            return web.json_response({"error": "cầu chưa sẵn sàng"}, status=503)
        try:
            body = await request.json()
            buoc = body.get("buoc")
            if not isinstance(buoc, list) or not buoc:
                raise ValueError("thiếu các bước hẹn giờ")
            out = h.tao(buoc, request.get("hass_user"))
        except (ValueError, TypeError, AttributeError) as e:
            return web.json_response({"error": str(e) or "dữ liệu sai"}, status=400)
        return self.json({"viec": [_xem(v) for v in out]})

    async def delete(self, request):
        h = request.app["hass"].data.get(KEY)
        if not h:
            return web.json_response({"error": "cầu chưa sẵn sàng"}, status=503)
        return self.json({"da_huy": h.huy(request.query.get("id", ""), request.get("hass_user"))})


VIEWS = [HenGioView]
