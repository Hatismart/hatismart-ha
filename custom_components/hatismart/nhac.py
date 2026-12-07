"""Tìm nhạc cho quản gia (1.27): công cụ chỉ-đọc "tim_nhac" — tìm bài hát / playlist / album / nghệ sĩ trên Spotify của nhà.

AI gọi tim_nhac("Sơn Tùng", "bai_hat") → cầu trả danh sách có uri spotify:… → AI gọi control play_music value = uri trên loa;
app phát (Sonos: thẳng; WiiM / loa mất đăng nhập Spotify: qua Spotify Connect bằng tài khoản Spotify của máy chủ nhà).

Dùng CHUNG phiên đăng nhập của tích hợp Spotify trong HA (entry.runtime_data.session) — không tự làm mới mã riêng, tránh hai
bên cùng làm mới làm hỏng mã đăng nhập. Chỉ đọc (GET /v1/search), không đổi gì trên Spotify hay HA.
Bật theo nhà: ai.json "nhac": true (mặc định tắt) + app gửi cau_chay có "tim_nhac".
"""
from __future__ import annotations

import json
import logging

from aiohttp import ClientTimeout

_LOGGER = logging.getLogger(__name__)

TOOL = {
    "name": "tim_nhac",
    "description": ("Tìm nhạc trên Spotify của nhà theo tên bài, ca sĩ, album, thể loại hoặc tâm trạng (ví dụ \"Sơn Tùng\", "
                    "\"nhạc thư giãn buổi tối\", \"lofi\"). Trả về playlist / album / bài hát có uri dạng spotify:…; phát bằng "
                    "control với action play_music, value = uri, trên loa phù hợp. Tìm theo ca sĩ thì trả playlist và bài của ca sĩ đó."),
    "input_schema": {
        "type": "object",
        "properties": {
            "tu_khoa": {"type": "string", "description": "Từ khoá tìm, giữ nguyên tiếng Việt có dấu nếu người dùng nói vậy"},
            "loai": {"type": "string", "enum": ["tat_ca", "bai_hat", "playlist", "album", "nghe_si"],
                     "description": "Loại cần tìm; ca sĩ dùng nghe_si; thể loại / tâm trạng dùng playlist; mặc định tat_ca"},
        },
        "required": ["tu_khoa"],
    },
}

NOTE = ("Người dùng muốn nghe bài, ca sĩ, album, playlist hay kiểu nhạc cụ thể (\"mở nhạc Sơn Tùng\", \"bật nhạc thư giãn\"): "
        "gọi tim_nhac rồi gọi control play_music với value = uri tìm được, trên loa trong phòng người dùng nói (không nói thì "
        "hỏi ngắn loa nào nếu nhà có nhiều loa). Ca sĩ / thể loại / tâm trạng thì ưu tiên playlist hơn một bài lẻ. "
        "Ca sĩ thì ưu tiên playlist kiểu \"This Is …\" của Spotify. Nói ngắn tên thứ sẽ phát. tim_nhac báo chưa có Spotify thì dùng preset loa WiiM hoặc link radio như cũ.")

# Không trả "nghệ sĩ" (spotify:artist): loa Sonos không phát được (UPnP 714, thử trên 104 ngày 07/12) → ca sĩ tìm playlist + bài
_LOAI = {"bai_hat": "track", "playlist": "playlist", "album": "album", "nghe_si": "playlist,track"}


def available(hass) -> bool:
    for e in hass.config_entries.async_entries("spotify"):
        if e.state.value == "loaded" and getattr(getattr(e, "runtime_data", None), "session", None) is not None:
            return True
    return False


def _dump(o) -> str:
    return json.dumps(o, ensure_ascii=False)


async def tim(hass, inp: dict) -> str:
    q = str(inp.get("tu_khoa") or "").strip()[:100]
    if not q:
        return _dump({"loi": "thiếu từ khoá"})
    entry = next((e for e in hass.config_entries.async_entries("spotify") if e.state.value == "loaded"), None)
    session = getattr(getattr(entry, "runtime_data", None), "session", None) if entry else None
    if session is None:
        return _dump({"loi": "Nhà chưa kết nối Spotify hoặc Spotify đang mất đăng nhập (quản trị bấm Kết nối Spotify trong app)"})
    loai = str(inp.get("loai") or "tat_ca")
    types = _LOAI.get(loai) or "track,playlist,album"
    try:
        await session.async_ensure_token_valid()
        token = session.token["access_token"]
        from homeassistant.helpers.aiohttp_client import async_get_clientsession
        async with async_get_clientsession(hass).get(
            "https://api.spotify.com/v1/search", params={"q": q, "type": types, "limit": "5", "market": "from_token"},
            headers={"Authorization": f"Bearer {token}"}, timeout=ClientTimeout(total=10)) as r:
            if r.status != 200:
                _LOGGER.warning("Spotify tìm '%s' lỗi %s", q, r.status)
                return _dump({"loi": f"Spotify trả lỗi {r.status}"})
            d = await r.json(content_type=None)
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("Spotify tìm lỗi: %s", e)
        return _dump({"loi": "Không tìm được trên Spotify lúc này"})

    out = []
    for key, ten_loai in (("playlists", "playlist"), ("albums", "album"), ("tracks", "bai_hat")):
        for it in ((d.get(key) or {}).get("items") or []):
            if not isinstance(it, dict) or not it.get("uri"):   # Spotify đôi khi trả mục rỗng (null) trong playlists
                continue
            o = {"loai": ten_loai, "ten": it.get("name", ""), "uri": it["uri"]}
            if it.get("artists"):
                o["ca_si"] = ", ".join(a.get("name", "") for a in it["artists"][:3] if isinstance(a, dict))
            if ten_loai == "playlist" and isinstance(it.get("owner"), dict):
                o["cua"] = it["owner"].get("display_name", "")
            out.append(o)
    return _dump(out[:12] if out else {"ket_qua": "không tìm thấy", "tu_khoa": q})
