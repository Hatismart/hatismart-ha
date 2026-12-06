"""Nhập dự án ETS (.knxproj) từ app — không cần máy tính để khai báo thiết bị KNX.

App gửi file .knxproj (+ mật khẩu nếu dự án có khoá) → cầu đọc bằng xknxproject (thư viện HA KNX đang dùng, có sẵn trên máy
chủ nhà) → ghép các địa chỉ nhóm thành thiết bị (đèn, dimmer, đèn TW, rèm, điều hoà, công tắc, cảm biến) + đoán phòng/tầng
→ app cho người dùng xem lại, sửa, bỏ chọn → app tạo thiết bị qua API KNX của HA (knx/create_entity, như thêm tay).
Cầu CHỈ ĐỌC file, không ghi gì vào HA ở bước này. File không lưu lại.

POST /api/hatismart/ets   (quản trị) multipart: file=<.knxproj>, mat_khau=<tuỳ chọn>
  → {du_an: {ten, ets, so_dia_chi}, thiet_bi: [{ten, loai, phong, tang, dia_chi: {vai_trò: "1/2/3"}, tin_cay}], le: [...]}
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
import unicodedata

from aiohttp import web

from homeassistant.components.http import HomeAssistantView

_LOGGER = logging.getLogger(__name__)
MAX_FILE = 60 * 1024 * 1024

# ---------------------------------------------------------------- chuẩn hoá tên


def fold(s: str) -> str:
    s = (s or "").replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", s.lower()).strip()


# hậu tố phản hồi / trạng thái (bóc trước), rồi tới vai trò điều khiển (so trên tên đã bỏ dấu, viết thường)
_FB_RE = re.compile(r"[\s\-_:/|(]*\b(fb|feedback|status|stt|tt|trang thai|phan hoi|state|response|resp|rm|ruckmeldung|zustand)\)?\s*$")
_ROLE_WORDS = [
    (r"on\s*/?\s*off|bat\s*/?\s*tat|switch|\bsw\b|\bonoff\b|an\s*/\s*aus|schalten", "sw"),
    (r"auf\s*/\s*ab|open\s*/?\s*close|up\s*/?\s*down|len\s*/?\s*xuong|dong\s*/?\s*mo|mo\s*/?\s*dong|move", "updown"),
    (r"\(?stop\)?|step|\bdung\b|\bstopp\b|lamelle", "stop"),
    (r"percent(age)?(\s*set)?|position|vi tri|\bpos\b|%", "pos"),
    (r"cct|color\s*temp|kelvin|nhiet do mau|\btw\b", "ct"),
    (r"helligkeit(swert)?|dimmen|dim(ming)?(\s*value)?|value|\bwert\b|\bval\b|gia tri|do sang|brightness", "bri"),
    (r"set\s*_?\s*temp|setpoint|set\s*point|nhiet do dat|dat nhiet", "set"),
    (r"room[\s_]*temp|current\s*temp|actual\s*temp|nhiet do phong|\btemp(erature)?\b|nhiet do", "cur"),
    (r"mode|che do", "mode"),
    (r"fan(\s*speed)?|toc do quat|toc do", "fan"),
]
_ROLE_RE = [(re.compile(r"[\s\-_:/|]*(" + p + r")\s*$"), r) for p, r in _ROLE_WORDS]
_COVER_HINT = ("motor", "rem", "curtain", "blind", "shutter", "cua cuon", "cuon")

_SWITCH_WORDS = ("quat", "o cam", "bom", "binh nong", "nong lanh", "socket", "fan", "pump", "may", "tivi", "tv", "loa", "rem",
                 "cong", "cua cuon", "chuong", "suoi", "say", "heater", "valve", "van ")
_LIGHT_WORDS = ("den", "dl", "downlight", "led", "hat", "chum", "tha", "op tran", "spot", "light", "lamp", "tranh", "chieu",
                "rang", "day led", "ngu", "san", "cot", "tuong")
_COVER_WORDS = ("rem", "curtain", "blind", "shutter", "cua cuon")
_CLIMATE_WORDS = ("dieu hoa", "dh", "ac ", "may lanh", "hvac", "climate", "thermostat", "fcu")


def _cut(raw: str, f_prefix: str) -> str:
    """Cắt chuỗi gốc (có dấu) theo số từ của phần đã bỏ dấu."""
    n = len(f_prefix.split())
    return " ".join(raw.split()[:n]).strip(" -_:/|(")


def split_role(name: str) -> tuple[str, str | None]:
    """'Đèn PK On/Off FB' → ('Đèn PK', 'sw_fb'); 'Motor1 P.Ăn Stop FB' → ('Motor1 P.Ăn', 'stop_fb')."""
    raw = re.sub(r"\s+", " ", (name or "").strip())
    f = fold(raw)
    fb = False
    m = _FB_RE.search(f)
    if m and m.start() > 0:
        fb = True
        raw, f = _cut(raw, f[: m.start()]), f[: m.start()].strip()
    for rx, role in _ROLE_RE:
        m = rx.search(f)
        if m and m.start() > 0:
            base = _cut(raw, f[: m.start()])
            return base or raw, role + ("_fb" if fb else "")
    return raw, ("fb" if fb else None)


def dpt_str(d) -> str:
    if not isinstance(d, dict) or d.get("main") is None:
        return ""
    return f"{d['main']}.{d['sub']:03d}" if d.get("sub") is not None else str(d["main"])


def role_from_dpt(dpt: str, role: str | None) -> str | None:
    """Sửa / bổ sung vai trò theo kiểu dữ liệu (DPT) khi tên không đủ rõ."""
    main = dpt.split(".")[0] if dpt else ""
    fb = bool(role and role.endswith("fb"))
    core = (role or "").removesuffix("_fb").removesuffix("fb") or None
    def r(x):
        return x + ("_fb" if fb else "")
    if dpt in ("1.008", "1.009") and core in (None, "sw", "updown"):
        return r("updown")
    if dpt in ("1.007", "1.010", "1.017") and core in (None, "sw", "stop"):
        return r("stop")
    if dpt == "3.007":
        return r("dim")
    if dpt == "7.600":
        return r("ct")
    if main == "9":
        return r(core) if core in ("set", "cur") else "cur"
    if main == "5":
        if core in ("pos", "fan", "mode", "bri"):
            return r(core)
        return r("bri")
    if core is None:
        return "sw_fb" if fb else ("sw" if main == "1" else None)
    return r(core)


def guess_kind(base: str, roles: set[str]) -> tuple[str, int]:
    """(loại, độ tin cậy 0–100)."""
    f = " " + fold(base) + " "
    if roles & {"set", "set_fb"} or (roles & {"mode"} and roles & {"cur"}) or any(w in f for w in _CLIMATE_WORDS) and roles & {"set", "cur", "mode"}:
        return "climate", 90
    if roles & {"updown", "updown_fb"} or (roles & {"pos", "pos_fb"} and any(w in f for w in _COVER_HINT)) or (
            any(w in f for w in _COVER_HINT) and roles & {"stop", "stop_fb", "sw"}):
        return "cover", 90
    if roles & {"pos"}:
        return "cover", 70
    if roles & {"ct", "ct_fb"}:
        return "tw", 85
    if roles & {"bri", "bri_fb", "dim"}:
        return "dimmer", 90
    if roles & {"sw", "sw_fb"}:
        if any(w in f for w in _COVER_WORDS):
            return "switch", 60
        if any((" " + w) in f for w in _SWITCH_WORDS):
            return "switch", 75
        if any((" " + w) in f for w in _LIGHT_WORDS):
            return "light", 90
        return "light", 60
    if roles <= {"cur", "cur_fb"}:
        return "sensor_temp", 70
    return "", 0


# ---------------------------------------------------------------- phòng / tầng

_FLOOR_RX = [
    (re.compile(r"\b(?:tang|t|floor|f|lau)\s*0*(\d{1,2})\b"), "Tầng {}"),
    (re.compile(r"\b(?:ham|basement|b)\s*0*(\d)\b"), "Hầm {}"),
]
_ROOM_ALIAS = {
    "pk": "Phòng khách", "p.khach": "Phòng khách", "p khach": "Phòng khách", "khach": "Phòng khách", "phong khach": "Phòng khách",
    "pa": "Phòng ăn", "p.an": "Phòng ăn", "phong an": "Phòng ăn", "shc": "Sảnh hành lang",
    "pb": "Phòng bếp", "p.bep": "Phòng bếp", "bep": "Phòng bếp", "phong bep": "Phòng bếp",
    "pn": "Phòng ngủ", "p.ngu": "Phòng ngủ", "phong ngu": "Phòng ngủ", "master": "Phòng ngủ master", "pnm": "Phòng ngủ master",
    "wc": "Vệ sinh", "nvs": "Vệ sinh", "vs": "Vệ sinh", "toilet": "Vệ sinh",
    "plv": "Phòng làm việc", "p.lam viec": "Phòng làm việc", "phong lam viec": "Phòng làm việc",
    "ptho": "Phòng thờ", "phong tho": "Phòng thờ", "pt": "Phòng thờ",
    "sanh": "Sảnh", "hien": "Ngoài hiên", "ngoai hien": "Ngoài hiên", "ngoai troi": "Ngoài trời", "san": "Sân",
    "cau thang": "Cầu thang", "thang": "Cầu thang", "gara": "Gara", "garage": "Gara", "ban cong": "Ban công",
}


def floor_of(*texts: str) -> str:
    for t in texts:
        f = fold(t)
        for rx, fmt in _FLOOR_RX:
            m = rx.search(f)
            if m:
                return fmt.format(int(m.group(1)))
    return ""


_GENERIC = {"on/off", "onoff", "on off", "dh", "dieu hoa", "hvac", "dimming", "dim", "dali", "rem", "curtain", "light", "lights",
            "den", "status", "feedback", "fb", "switch", "cong tac", "scene", "scenes", "canh", "sensor", "sensors", "cam bien",
            "khac", "other", "out", "output", "actuator", "relay", "ro le", "kenh", "channel", "motor", "motors", "test"}


def _is_generic(name: str) -> bool:
    """Tên nhóm chỉ nói chức năng / tầng / số (On/Off T1, Dali T2, HVAC, 1…) — không phải tên phòng."""
    f = fold(name)
    f2 = re.sub(r"\b(tang|t|floor|lau|f)\s*\d+\b", " ", f)
    f2 = re.sub(r"\d+", " ", f2)
    f2 = re.sub(r"\s+", " ", f2).strip(" -_/.")
    return not f2 or f2 in _GENERIC or any(f2.startswith(g + " ") for g in _GENERIC)


_P_ABBR = re.compile(r"(?:^|[\s(])[Pp]\.\s?([^\s\d][^\s]*(?:\s\d)?)")


def room_of(base: str, mid_name: str, main_name: str) -> str:
    # 1) tên viết tắt trong tên thiết bị: "Đèn Sao P.Ăn T1" → Phòng Ăn; "PK" → Phòng khách
    m = _P_ABBR.search(base or "")
    if m:
        w = m.group(1).strip()
        num = re.search(r"(\d+)$", w)
        w0 = w[: num.start()] if num else w
        al = _ROOM_ALIAS.get(fold("p." + w0)) or _ROOM_ALIAS.get(fold(w0))
        name = al or "Phòng " + w0[:1].upper() + w0[1:].lower()
        return f"{name} {num.group(1)}" if num else name
    f = fold(base)
    for k in sorted(_ROOM_ALIAS, key=len, reverse=True):
        if re.search(r"(^|[\s.\-_])" + re.escape(k) + r"($|[\s.\-_])", f):
            return _ROOM_ALIAS[k]
    # 2) tên nhóm (giữa rồi chính) nếu là tên phòng thật
    for cand in (mid_name, main_name):
        # "On Off Sân Vườn" → "Sân Vườn"
        cand = re.sub(r"(?i)^\s*(on\s*/?\s*off|dali|hvac|c[oô]ng t[aắ]c|c[aả]m bi[eế]n|dh)\s+", "", cand or "")
        if cand and not _is_generic(cand):
            fc = fold(cand)
            return _ROOM_ALIAS.get(fc, cand.strip())
    return ""


def nice_name(base: str, kind: str, room: str) -> str:
    n = re.sub(r"\s+", " ", base).strip(" -_.")
    if kind == "climate" and re.match(r"(?i)^(dh|ac)\s", n):
        return "Điều hoà " + n[3:]
    if kind == "climate" and "dieu hoa" not in fold(n):
        return f"Điều hoà {room}".strip() if room and len(n) <= 12 else f"Điều hoà {n}"
    if kind == "cover" and fold(n).startswith("motor"):
        n = re.sub(r"(?i)^motor\s*(\d*)", lambda m: f"Rèm {m.group(1)}".strip(), n)
    return n


# ---------------------------------------------------------------- ghép thiết bị


def analyze(proj: dict) -> dict:
    gas: dict = proj.get("group_addresses") or {}
    # tên nhóm giữa / nhóm chính cho từng địa chỉ
    mid_of, main_of = {}, {}

    def walk(ranges: dict, path: list[str]):
        for key, r in (ranges or {}).items():
            p2 = path + [r.get("name") or ""]
            for a in r.get("group_addresses") or []:
                main_of[a] = p2[0]
                mid_of[a] = p2[-1] if len(p2) > 1 else ""
            walk(r.get("group_ranges") or {}, p2)
    walk(proj.get("group_ranges") or {}, [])

    groups: dict[tuple, dict] = {}
    odd = []
    for addr, g in gas.items():
        name = g.get("name") or ""
        base, role = split_role(name)
        dpt = dpt_str(g.get("dpt"))
        role = role_from_dpt(dpt, role)
        if not role:
            odd.append({"dia_chi": addr, "ten": name, "dpt": dpt})
            continue
        # gom theo (tên gốc, nhóm chính) — cùng tên ở tầng khác là thiết bị khác
        key = (fold(base), main_of.get(addr, ""))
        d = groups.setdefault(key, {"base": base, "roles": {}, "main": main_of.get(addr, ""), "mid": mid_of.get(addr, ""), "dpts": {}})
        if role in d["roles"]:
            # trùng vai trò (2 địa chỉ cùng "On/Off") → giữ địa chỉ đầu, ghi lẻ
            odd.append({"dia_chi": addr, "ten": name, "dpt": dpt})
            continue
        d["roles"][role] = addr
        d["dpts"][role] = dpt

    out = []
    for d in groups.values():
        roles = set(d["roles"])
        kind, conf = guess_kind(d["base"], roles)
        fm, fb_ = fold(d["main"]), fold(d["base"])
        only_cmd = roles <= {"sw"}
        # nút bấm công tắc / cảm biến (chỉ có 1 địa chỉ, không phản hồi, nằm trong nhóm Công tắc/Cảm biến/Scene hoặc tên CT…/CB…/Nút)
        if only_cmd and (fm.startswith(("cam bien", "sensor", "motion")) or re.match(r"(cb|cam bien|pir|sensor)\b", fb_)):
            kind, conf = "cam_bien", 50
        elif only_cmd and (fm.startswith(("cong tac", "keypad", "button", "nut", "scene", "canh"))
                           or re.match(r"(ct|nut|button|btn|in\d)\b", fb_) or "nhan dai" in fb_ or re.fullmatch(r"[\d.\s]+", fb_)):
            kind, conf = "nut", 30
        if not kind:
            for r, a in d["roles"].items():
                odd.append({"dia_chi": a, "ten": f"{d['base']} ({r})", "dpt": d["dpts"].get(r, "")})
            continue
        # thiếu địa chỉ điều khiển → giảm tin cậy
        need = {"light": "sw", "switch": "sw", "dimmer": "sw", "tw": "sw", "cover": "updown", "climate": "sw"}.get(kind)
        if need and need not in roles and not (kind == "dimmer" and "bri" in roles) and not (kind == "cover" and "pos" in roles):
            conf = min(conf, 40)
        room = room_of(d["base"], d["mid"], d["main"])
        out.append({
            "ten": nice_name(d["base"], kind, room),
            "loai": kind,
            "phong": room,
            "tang": floor_of(d["mid"], d["main"], d["base"]),
            "dia_chi": d["roles"],
            "dpt": d["dpts"],
            "tin_cay": conf,
        })
    out.sort(key=lambda x: (x["tang"], x["phong"], x["loai"], x["ten"]))
    return {"thiet_bi": out, "le": sorted(odd, key=lambda x: x["dia_chi"])}


def used_addresses(hass, addrs: list[str]) -> set[str]:
    """Địa chỉ nhóm đã có thiết bị KNX dùng trong HA (YAML hoặc tạo bằng giao diện) — để không tạo trùng."""
    try:
        from xknx.telegram.address import GroupAddress
        try:
            from homeassistant.components.knx.const import KNX_MODULE_KEY
            mod = hass.data.get(KNX_MODULE_KEY)
        except ImportError:
            mod = hass.data.get("knx")
        xknx = getattr(mod, "xknx", None)
        if xknx is None:
            return set()
        devs = list(xknx.devices)
        used = set()
        for a in addrs:
            try:
                g = GroupAddress(a)
            except Exception:  # noqa: BLE001
                continue
            if any(d.has_group_address(g) for d in devs):
                used.add(a)
        return used
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("Không đọc được thiết bị KNX đang có: %s", e)
        return set()


def parse_file(path: str, password: str | None) -> dict:
    from xknxproject import XKNXProj  # có sẵn khi HA đã cài tích hợp KNX
    return XKNXProj(path=path, password=password or None, language="vi-VN").parse()


class EtsView(HomeAssistantView):
    url = "/api/hatismart/ets"
    name = "api:hatismart:ets"

    async def post(self, request):
        u = request.get("hass_user")
        if not (u and u.is_admin):
            return web.json_response({"error": "chỉ quản trị mới nhập được dự án ETS"}, status=403)
        hass = request.app["hass"]
        try:
            reader = await request.multipart()
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "cần gửi file .knxproj"}, status=400)
        password = None
        fd, tmp = tempfile.mkstemp(suffix=".knxproj")
        size = 0
        try:
            with os.fdopen(fd, "wb") as f:
                while (part := await reader.next()) is not None:
                    if part.name == "mat_khau":
                        password = (await part.text()).strip() or None
                    elif part.name == "file":
                        while chunk := await part.read_chunk(256 * 1024):
                            size += len(chunk)
                            if size > MAX_FILE:
                                return web.json_response({"error": "file quá lớn (tối đa 60 MB)"}, status=413)
                            f.write(chunk)
            if size == 0:
                return web.json_response({"error": "chưa có file"}, status=400)
            try:
                proj = await hass.async_add_executor_job(parse_file, tmp, password)
            except ImportError:
                return web.json_response({"error": "máy chủ chưa có tích hợp KNX — cài KNX trước rồi nhập lại"}, status=400)
            except Exception as e:  # noqa: BLE001
                msg = str(e) or e.__class__.__name__
                low = msg.lower()
                if "password" in low or "encrypt" in low or "decrypt" in low or e.__class__.__name__ == "InvalidPasswordException":
                    msg = "Mật khẩu ETS chưa đúng, thử lại" if password else "Dự án có mật khẩu — nhập mật khẩu ETS rồi thử lại"
                    return web.json_response({"error": msg, "can_mat_khau": True}, status=400)
                _LOGGER.warning("Đọc ETS lỗi: %s", msg)
                return web.json_response({"error": f"không đọc được dự án: {msg[:200]}"}, status=400)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        res = await hass.async_add_executor_job(analyze, proj)
        used = used_addresses(hass, [a for d in res["thiet_bi"] for a in d["dia_chi"].values()])
        for d in res["thiet_bi"]:
            d["da_co"] = any(a in used for a in d["dia_chi"].values())
        res["co_knx"] = bool(used) or bool(hass.config_entries.async_entries("knx"))
        info = proj.get("info") or {}
        res["du_an"] = {"ten": info.get("name", ""), "ets": info.get("tool_version", ""), "so_dia_chi": len(proj.get("group_addresses") or {})}
        _LOGGER.info("Nhập ETS '%s': %d địa chỉ → %d thiết bị, %d lẻ", res["du_an"]["ten"], res["du_an"]["so_dia_chi"],
                     len(res["thiet_bi"]), len(res["le"]))
        return web.json_response(res)


VIEWS = [EtsView]
