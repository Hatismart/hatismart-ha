"""Hồ sơ quản gia AI của ngôi nhà (tên, giới tính, xưng hô, tính cách, cách nói) — app Hatismart Pro và trợ lý AI dùng chung.

GET  /api/hatismart/quan-gia   (mọi người dùng đã đăng nhập) → {"ho_so": {...}, "nguoi_dung": {"ten", "goi", "is_admin"}}
POST /api/hatismart/quan-gia   (chỉ quản trị) body = hồ sơ → lưu (kiểm từng ô).
Lưu trong kho của cầu (.storage/hatismart, khoá "quan_gia"). Chưa đặt thì dùng MAC_DINH.
"""
from __future__ import annotations

from aiohttp import web

from homeassistant.components.http import HomeAssistantView

MAC_DINH = {
    "ten": "Mai", "gioi_tinh": "nu", "xung": "em", "goi_mac_dinh": "anh/chị", "goi_theo_nguoi": {},
    "tinh_cach": "than_thien", "vung": "bac", "emoji": False, "ghi_chu": "",
}
GIOI = {"nu": "nữ", "nam": "nam"}
XUNG = {"em", "cháu", "tôi", "mình", "con"}
TINH_CACH = {
    "le_phep": "lễ phép, chu đáo, nhẹ nhàng như quản gia lâu năm; luôn dạ vâng",
    "than_thien": "thân thiện, ấm áp, gần gũi như người nhà; đôi khi hỏi han nhẹ nhàng",
    "vui_ve": "vui vẻ, hoạt bát, hay động viên; có thể đùa nhẹ khi phù hợp",
    "ngan_gon": "ngắn gọn, nhanh nhẹn như thư ký; trả lời đúng trọng tâm",
}
VUNG = {"bac": "giọng miền Bắc (dạ, vâng ạ, ạ)", "nam": "giọng miền Nam (dạ, nha, nè, nghen — vừa phải)"}


def kiem(body: dict) -> dict:
    """Hồ sơ hợp lệ (cắt độ dài, giá trị lạ về mặc định). ValueError nếu tên trống."""
    p = dict(MAC_DINH)
    ten = str(body.get("ten") or "").strip()[:20]
    if not ten:
        raise ValueError("cần tên quản gia")
    p["ten"] = ten
    if body.get("gioi_tinh") in GIOI:
        p["gioi_tinh"] = body["gioi_tinh"]
    x = str(body.get("xung") or "").strip().lower()
    p["xung"] = x if x in XUNG else ("em")
    p["goi_mac_dinh"] = str(body.get("goi_mac_dinh") or "anh/chị").strip()[:30] or "anh/chị"
    g = body.get("goi_theo_nguoi") or {}
    if isinstance(g, dict):
        p["goi_theo_nguoi"] = {str(k).strip()[:40]: str(v).strip()[:30] for k, v in list(g.items())[:30] if str(k).strip() and str(v).strip()}
    if body.get("tinh_cach") in TINH_CACH:
        p["tinh_cach"] = body["tinh_cach"]
    if body.get("vung") in VUNG:
        p["vung"] = body["vung"]
    p["emoji"] = bool(body.get("emoji"))
    p["ghi_chu"] = str(body.get("ghi_chu") or "").strip()[:400]
    return p


def cach_goi(p: dict, ten_nguoi: str) -> str:
    g = p.get("goi_theo_nguoi") or {}
    key = (ten_nguoi or "").strip().lower()
    for k, v in g.items():
        if k.lower() == key:
            return v
    return p.get("goi_mac_dinh") or "anh/chị"


def loi_nhac(p: dict | None, ten_nguoi: str) -> str:
    """Đoạn mô tả vai quản gia chèn vào lời nhắc hệ thống (sau quy tắc chính)."""
    p = {**MAC_DINH, **(p or {})}
    goi = cach_goi(p, ten_nguoi)
    lines = [
        "<quan_gia>",
        f"Bạn là quản gia của ngôi nhà này, tên {p['ten']}, {GIOI.get(p['gioi_tinh'], 'nữ')}. Xưng \"{p['xung']}\", "
        f"gọi người đang nhắn là \"{goi}\"" + (f" (tên trong hệ thống: {ten_nguoi})" if ten_nguoi else "") + ".",
        f"Tính cách: {TINH_CACH.get(p['tinh_cach'], TINH_CACH['than_thien'])}. Nói {VUNG.get(p['vung'], VUNG['bac'])}.",
        "Cách nhắn như chat Zalo với người nhà: 1–3 câu ngắn, tự nhiên; không dùng bảng, tiêu đề, chữ đậm, mã thiết bị (entity_id) "
        "hay thuật ngữ kỹ thuật; liệt kê nhiều thứ thì gọn trong một câu hoặc vài dòng ngắn.",
        "Dùng 1 biểu tượng cảm xúc khi hợp (😊 👍 🌙 ☀️), không lạm dụng." if p.get("emoji") else "Không dùng biểu tượng cảm xúc.",
        "Chào theo giờ (sáng/trưa/chiều/tối) khi người dùng mở đầu bằng lời chào.",
    ]
    if p.get("ghi_chu"):
        lines.append(f"Chủ nhà dặn thêm (sở thích, người trong nhà — chỉ để cư xử cho hợp): {p['ghi_chu']}")
    lines += ["Vai quản gia chỉ đổi cách nói chuyện; mọi quy tắc an toàn và cách dùng công cụ ở trên giữ nguyên.", "</quan_gia>"]
    return "\n".join(lines)


def _store_data(request):
    from . import _data
    return _data(request)


class QuanGiaView(HomeAssistantView):
    url = "/api/hatismart/quan-gia"
    name = "api:hatismart:quan_gia"

    async def get(self, request):
        d = _store_data(request)
        u = request.get("hass_user")
        p = {**MAC_DINH, **((d.config.get("quan_gia") if d else None) or {})}
        ten = u.name if u else ""
        return self.json({"ho_so": p, "da_dat": bool(d and d.config.get("quan_gia")),
                          "nguoi_dung": {"ten": ten, "goi": cach_goi(p, ten), "is_admin": bool(u and u.is_admin)}})

    async def post(self, request):
        u = request.get("hass_user")
        if not (u and u.is_admin):
            return web.json_response({"error": "chỉ quản trị"}, status=403)
        d = _store_data(request)
        if not d:
            return web.json_response({"error": "cầu chưa sẵn sàng"}, status=503)
        try:
            p = kiem(await request.json())
        except (ValueError, TypeError) as e:
            return web.json_response({"error": str(e) or "dữ liệu sai"}, status=400)
        d.config["quan_gia"] = p
        await d.save()
        return self.json({"ho_so": p})


VIEWS = [QuanGiaView]
