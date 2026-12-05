"""Giọng đọc của quản gia qua máy đọc giọng nói Hatismart (VieNeu-TTS, API kiểu OpenAI) — tự nhiên hơn giọng có sẵn của iPhone.

GET  /api/hatismart/giong-noi                 → {co, giong, danh_sach:[{id, mo_ta, gioi}]} (mọi người dùng)
POST /api/hatismart/giong-noi {text, giong?}   → audio/wav (mọi người dùng; tối đa 600 ký tự)
POST /api/hatismart/giong-noi/cai-dat {url?, khoa?, giong?} → lưu (quản trị). Khoá không bao giờ trả ra ngoài.
"""
from __future__ import annotations

import logging
import time

from aiohttp import ClientTimeout, web

from homeassistant.components.http import HomeAssistantView
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
_cache: dict = {"t": 0, "ds": []}


def _cfg(hass) -> dict:
    d = hass.data.get(DOMAIN)
    return (d.config.get("giong_noi") if d else None) or {}


async def _voices(hass, c: dict) -> list:
    if time.time() - _cache["t"] < 3600 and _cache["ds"]:
        return _cache["ds"]
    try:
        async with async_get_clientsession(hass).get(c["url"].rstrip("/") + "/v1/voices", headers={"Authorization": f"Bearer {c.get('khoa', '')}"},
                                                     timeout=ClientTimeout(total=8)) as r:
            data = (await r.json()).get("data", [])
        _cache.update(t=time.time(), ds=[{"id": v["id"], "mo_ta": v.get("description", ""), "gioi": v.get("gender", "")} for v in data])
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("giọng nói: %s", e)
    return _cache["ds"]


class GiongNoiView(HomeAssistantView):
    url = "/api/hatismart/giong-noi"
    name = "api:hatismart:giong_noi"

    async def get(self, request):
        hass = request.app["hass"]
        c = _cfg(hass)
        if not c.get("url"):
            return self.json({"co": False})
        return self.json({"co": True, "giong": c.get("giong") or "Ngọc Huyền", "danh_sach": await _voices(hass, c)})

    async def post(self, request):
        hass = request.app["hass"]
        c = _cfg(hass)
        if not c.get("url"):
            return web.json_response({"error": "chưa cài máy đọc giọng nói"}, status=404)
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "dữ liệu sai"}, status=400)
        text = str(body.get("text") or "").strip()[:600]
        if not text:
            return web.json_response({"error": "thiếu câu"}, status=400)
        payload = {"model": "vieneu-v3-turbo", "input": text, "voice": str(body.get("giong") or c.get("giong") or "Ngọc Huyền"),
                   "response_format": "wav"}
        try:
            async with async_get_clientsession(hass).post(c["url"].rstrip("/") + "/v1/audio/speech", json=payload,
                                                          headers={"Authorization": f"Bearer {c.get('khoa', '')}"},
                                                          timeout=ClientTimeout(total=40)) as r:
                if r.status != 200:
                    return web.json_response({"error": f"máy đọc trả lỗi {r.status}"}, status=502)
                audio = await r.read()
        except Exception as e:  # noqa: BLE001
            return web.json_response({"error": f"không tới được máy đọc: {e.__class__.__name__}"}, status=502)
        return web.Response(body=audio, content_type="audio/wav", headers={"Cache-Control": "no-store"})


class GiongNoiCaiDatView(HomeAssistantView):
    url = "/api/hatismart/giong-noi/cai-dat"
    name = "api:hatismart:giong_noi:cai_dat"

    async def post(self, request):
        u = request.get("hass_user")
        if not (u and u.is_admin):
            return web.json_response({"error": "chỉ quản trị"}, status=403)
        hass = request.app["hass"]
        d = hass.data.get(DOMAIN)
        if not d:
            return web.json_response({"error": "cầu chưa sẵn sàng"}, status=503)
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "dữ liệu sai"}, status=400)
        c = dict(d.config.get("giong_noi") or {})
        for k in ("url", "khoa", "giong"):
            if k in body:
                c[k] = str(body[k] or "").strip()[:300]
        d.config["giong_noi"] = c
        await d.save()
        _cache.update(t=0, ds=[])
        return self.json({"co": bool(c.get("url")), "giong": c.get("giong") or "Ngọc Huyền"})


VIEWS = [GiongNoiView, GiongNoiCaiDatView]
