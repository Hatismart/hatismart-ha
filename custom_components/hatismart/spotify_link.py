"""Kết nối / đăng nhập lại Spotify của Home Assistant ngay trong app Hatismart Pro (không cần vào giao diện HA).

GET  /api/hatismart/spotify                     → trạng thái (quản trị)
POST /api/hatismart/spotify {"op": "bat_dau"}   → mở phiên đăng nhập (đăng nhập lại nếu đã có, thêm mới nếu chưa) → {flow_id, url}
     App mở url trong trình duyệt nhúng; Spotify chuyển về …/redirect/oauth?code&state → app gọi /auth/external/callback của HA
POST /api/hatismart/spotify {"op": "xong", "flow_id"} → hoàn tất phiên → {ok, ket_qua}
Cần sẵn "khoá ứng dụng" Spotify (Application Credentials) trên HA — không có thì báo cho kỹ thuật.
"""
from __future__ import annotations

import logging

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER

_LOGGER = logging.getLogger(__name__)
DOMAIN_SP = "spotify"


def _admin(request) -> bool:
    u = request.get("hass_user")
    return bool(u and u.is_admin)


async def _drive(hass, res: dict) -> dict:
    """Đi qua các bước biểu mẫu không cần người dùng (xác nhận đăng nhập lại, chọn khoá ứng dụng) tới bước mở trang Spotify."""
    for _ in range(5):
        if res.get("type") != "form":
            return res
        step = res.get("step_id")
        if step == "reauth_confirm":
            res = await hass.config_entries.flow.async_configure(res["flow_id"], {})
        elif step == "pick_implementation":
            opts = []
            for f in (res.get("data_schema").schema if res.get("data_schema") else {}):
                try:
                    opts = list(res["data_schema"].schema[f].container)
                except Exception:  # noqa: BLE001
                    pass
            if not opts:
                return res
            res = await hass.config_entries.flow.async_configure(res["flow_id"], {"implementation": opts[0]})
        else:
            return res
    return res


class SpotifyView(HomeAssistantView):
    url = "/api/hatismart/spotify"
    name = "api:hatismart:spotify"

    async def get(self, request):
        if not _admin(request):
            return web.json_response({"error": "chỉ quản trị"}, status=403)
        hass = request.app["hass"]
        es = hass.config_entries.async_entries(DOMAIN_SP)
        e = es[0] if es else None
        sp = [s for s in hass.states.async_all("media_player")
              if s.entity_id.startswith("media_player.spotify") and s.state != "unavailable"]
        return self.json({
            "co_tich_hop": bool(e), "tai_khoan": e.title if e else "", "trang_thai": e.state.value if e else "",
            # 1.27: mã đăng nhập Spotify hỏng (HA đang chờ đăng nhập lại / lỗi cài) → app nhắc quản trị bấm Kết nối Spotify
            "can_dang_nhap_lai": bool(e and (e.state.value in ("setup_error", "setup_retry")
                                             or any(f.get("context", {}).get("source") == SOURCE_REAUTH
                                                    for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN_SP)))),
            "hoat_dong": bool(e and e.state.value == "loaded" and sp),
            "loa_spotify": [{"entity_id": s.entity_id, "nguon": s.attributes.get("source_list") or []} for s in sp],
        })

    async def post(self, request):
        if not _admin(request):
            return web.json_response({"error": "chỉ quản trị"}, status=403)
        hass = request.app["hass"]
        try:
            body = await request.json()
        except ValueError:
            body = {}
        op = body.get("op")
        try:
            if op == "bat_dau":
                es = hass.config_entries.async_entries(DOMAIN_SP)
                # bỏ phiên dở dang cũ của Spotify
                for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN_SP):
                    hass.config_entries.flow.async_abort(f["flow_id"])
                if es:
                    e = es[0]
                    # HA < 2026.9.3: bước đăng nhập lại đọc e.data["id"] mà mục Spotify không có → KeyError 'id' (app báo lỗi "id";
                    # HA tự đăng nhập lại khi mã hết hạn ban đêm cũng hỏng như vậy). Thêm "id" = mã tài khoản Spotify (unique_id);
                    # HA mới bỏ qua khoá này. Chỉ thêm, không đổi gì khác (issue home-assistant/core#182271, PR #182290).
                    if "id" not in e.data:
                        hass.config_entries.async_update_entry(e, data={**e.data, "id": e.unique_id or e.title})
                        _LOGGER.info("Spotify: thêm 'id' vào mục để đăng nhập lại chạy được trên HA cũ")
                    res = await hass.config_entries.flow.async_init(
                        DOMAIN_SP, context={"source": SOURCE_REAUTH, "entry_id": e.entry_id, "title_placeholders": {"name": e.title}},
                        data=dict(e.data))
                else:
                    res = await hass.config_entries.flow.async_init(DOMAIN_SP, context={"source": SOURCE_USER})
                res = await _drive(hass, res)
                if res.get("type") == "external":
                    return self.json({"flow_id": res["flow_id"], "url": res["url"]})
                if res.get("type") == "abort":
                    r = res.get("reason", "")
                    msg = "Máy chủ chưa có khoá ứng dụng Spotify, cần kỹ thuật Hatismart cài một lần" if "credential" in r else r
                    return web.json_response({"error": msg, "ly_do": r}, status=400)
                return web.json_response({"error": f"bước lạ: {res.get('type')} {res.get('step_id')}"}, status=400)
            if op == "xong":
                res = await hass.config_entries.flow.async_configure(str(body.get("flow_id") or ""))
                ok = res.get("type") == "create_entry" or res.get("reason") in ("reauth_successful", "already_configured")
                return self.json({"ok": ok, "ket_qua": res.get("reason") or res.get("type")})
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("Spotify: %r", e)
            msg = f"{e.__class__.__name__}: {e}" if isinstance(e, KeyError) else (str(e) or e.__class__.__name__)
            return web.json_response({"error": msg}, status=400)
        return web.json_response({"error": "op sai"}, status=400)


VIEWS = [SpotifyView]
