"""Công cụ chỉ-đọc của quản gia chạy NGAY TRONG CẦU (1.25) — nhanh hơn để app làm.

Trước đây mỗi lần AI cần xem trạng thái, app phải tải toàn bộ trạng thái nhà qua mạng rồi gửi kết quả lên lại (một vòng
app ↔ cầu nữa). App ≥ 1.25 gửi kèm "cau_chay": ["get_states", "tim_thiet_bi"] → cầu đọc thẳng trạng thái trong HA rồi hỏi
tiếp AI ngay, chỉ trả về app khi có câu trả lời hoặc lệnh cần app làm (control, hẹn giờ…). App cũ không gửi → như cũ.

Phạm vi y hệt app (ProAssistant.swift — ProAIRunner.getStates / timThietBi):
- Thiết bị được phép = các dòng trong khối <thiet_bi> app gửi (app chỉ đưa phòng người đó được thấy).
- Thành viên ("vai": "thanh_vien"): tim_thiet_bi chỉ trong danh sách đó. Quản trị/quản lý ("day_du"): tìm cả máy chủ, thiết bị
  tìm thấy được thêm vào danh sách và báo về app ("them_thiet_bi") để lệnh control sau đó dùng được.
Chỉ đọc — không gọi dịch vụ, không ghi gì vào HA.
"""
from __future__ import annotations

import json
import re
import unicodedata

READ_ONLY = {"get_states", "tim_thiet_bi"}

_ID_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
_TIN_RE = re.compile(r"\[thiết bị: ([^\]]+)\]")
_ON = {"on", "open", "opening", "playing", "cool", "heat", "dry", "fan_only", "auto", "heat_cool", "unlocked"}
_SKIP = {"update", "automation", "zone", "sun", "conversation", "tts", "stt", "event", "image", "ai_task", "device_tracker"}
_KEEP = ("current_position", "temperature", "current_temperature", "hvac_modes", "fan_mode", "fan_modes", "percentage",
         "percentage_step", "oscillating", "preset_mode", "source", "media_title", "unit_of_measurement", "device_class")


def fold(s: str) -> str:
    s = (s or "").replace("đ", "d").replace("Đ", "D")
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn").lower()


def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _bool(v):
    if isinstance(v, bool):
        return v
    s = str(v).lower() if v is not None else ""
    return True if s in ("true", "1", "on", "bat", "có") else (False if s in ("false", "0", "off", "tat") else None)


def devices_from_context(context: str, full: bool) -> dict:
    """entity_id → {name, room, floor} từ khối <thiet_bi> (dòng: entity_id | tên | phòng | tầng | trạng thái | khả năng)."""
    devs: dict = {}
    for line in context.splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 2 and _ID_RE.match(parts[0]) and parts[0] not in devs:
            devs[parts[0]] = {"name": parts[1], "room": parts[2] if len(parts) > 2 else "", "floor": parts[3] if len(parts) > 3 else ""}
    if full:   # app cũng cho quản trị dùng thiết bị nhắc trong tin quản gia đã nhắn
        for m in _TIN_RE.finditer(context):
            for i in m.group(1).split(","):
                i = i.strip()
                if _ID_RE.match(i) and i not in devs:
                    devs[i] = {"name": i, "room": "", "floor": ""}
    return devs


def _compact(eid: str, st, devs: dict) -> dict:
    d = devs.get(eid) or {}
    o = {"entity_id": eid, "name": d.get("name") or eid, "room": d.get("room", ""), "floor": d.get("floor", "")}
    if st is None:
        o["error"] = "không đọc được trạng thái"
        return o
    o["state"] = st.state
    a = st.attributes
    b = _num(a.get("brightness"))
    if b is not None:
        o["brightness_pct"] = round(b / 255 * 100)
    v = _num(a.get("volume_level"))
    if v is not None:
        o["volume_pct"] = round(v * 100)
    for k in _KEEP:
        if a.get(k) is not None:
            o[k] = a[k]
    return o


def _fmt(v) -> str:
    f = _num(v)
    return (str(int(f)) if f is not None and f == int(f) else str(v)) if f is not None else str(v)


def short_state(st) -> str:
    """Trạng thái gọn cho cột trạng thái của <thiet_bi> (1.26): "on 80%", "cool 26°C (phòng 28°C)", "open 50%"."""
    if st is None:
        return "không đọc được"
    a, out = st.attributes, [st.state]
    b = _num(a.get("brightness"))
    if b is not None and st.state == "on":
        out.append(f"{round(b / 255 * 100)}%")
    if a.get("temperature") is not None and st.entity_id.startswith("climate."):
        out.append(f"{_fmt(a['temperature'])}°C")
    if a.get("current_temperature") is not None:
        out.append(f"(phòng {_fmt(a['current_temperature'])}°C)")
    if a.get("current_position") is not None:
        out.append(f"{_fmt(a['current_position'])}%")
    if a.get("percentage") is not None and st.state == "on":
        out.append(f"{_fmt(a['percentage'])}%")
    v = _num(a.get("volume_level"))
    if v is not None and st.entity_id.startswith("media_player."):
        out.append(f"âm lượng {round(v * 100)}%")
    if a.get("media_title"):
        out.append(f"đang phát {str(a['media_title'])[:40]}")
    if a.get("unit_of_measurement") and not st.entity_id.startswith("climate."):
        out.append(str(a["unit_of_measurement"]))
    return " ".join(out)


def fresh_context(hass, context: str) -> str:
    """Thay cột trạng thái (cột 5) của mỗi dòng thiết bị trong <thiet_bi> bằng trạng thái đọc ngay trong HA (1.26).
    Dòng không đúng dạng giữ nguyên. Chỉ đọc."""
    from homeassistant.helpers import entity_registry as er
    reg = er.async_get(hass)
    out = []
    for line in context.splitlines():
        parts = line.split("|")
        eid = parts[0].strip() if parts else ""
        if len(parts) >= 5 and _ID_RE.match(eid):
            st = short_state(hass.states.get(eid))
            ent = reg.async_get(eid) if eid.startswith("media_player.") else None
            if ent and ent.platform in ("linkplay", "wiim"):   # 1.27.2: AI biết loa WiiM (tên như "Office") để dùng preset
                st += " · loa WiiM, có preset"
            parts[4] = " " + st.replace("|", "/") + " "
            line = "|".join(parts)
        out.append(line)
    return "\n".join(out)


def _dump(o) -> str:
    return json.dumps(o, ensure_ascii=False, default=str)


def get_states(hass, inp: dict, devs: dict) -> str:
    want = inp.get("entity_ids")
    if isinstance(want, list) and want:
        ids = [str(i) for i in want]
    else:
        ids = sorted(i for i in devs if not i.startswith(("scene.", "script.")))
        area = fold(str(inp.get("area") or ""))
        if area:
            def hit(i):
                r, f = fold(devs[i].get("room", "")), fold(devs[i].get("floor", ""))
                return (r and (area in r or r in area)) or (f and (area in f or f in area))
            ids = [i for i in ids if hit(i)]
        dom = str(inp.get("domain") or "")
        if dom:
            ids = [i for i in ids if i.startswith(dom + ".")]
        if _bool(inp.get("only_on")) is True:
            def on(i):
                s = hass.states.get(i)
                st = s.state if s else ""
                return st in _ON or (i.startswith("media_player.") and st == "paused")
            ids = [i for i in ids if on(i)]
    out = [{"entity_id": i, "error": "không có thiết bị này hoặc không có quyền"} if i not in devs
           else _compact(i, hass.states.get(i), devs) for i in ids[:80]]
    return _dump(out)


def tim_thiet_bi(hass, inp: dict, devs: dict, full: bool, added: list) -> str:
    words = [w for w in fold(str(inp.get("tu_khoa") or "")).split() if w]
    dom = str(inp.get("domain") or "")
    hits = []
    for st in hass.states.async_all():
        eid = st.entity_id
        d = eid.split(".", 1)[0]
        if d in _SKIP or (dom and d != dom):
            continue
        if not full and eid not in devs:
            continue
        hay = fold(f"{st.attributes.get('friendly_name') or ''} {eid}")
        if all(w in hay for w in words):
            hits.append(st)
    hits.sort(key=lambda s: (1 if s.state == "unavailable" else 0, s.entity_id))
    top = hits[:15]
    if full:
        for s in top:
            if s.entity_id not in devs:
                name = s.attributes.get("friendly_name") or s.entity_id
                devs[s.entity_id] = {"name": name, "room": "", "floor": ""}
                added.append({"entity_id": s.entity_id, "name": name})
    out = []
    for s in top:
        o = _compact(s.entity_id, s, devs)
        if o["name"] == s.entity_id:
            o["name"] = s.attributes.get("friendly_name") or s.entity_id
        out.append(o)
    if not out:
        return "Không tìm thấy thiết bị nào khớp"
    return _dump(out) + (f" (còn {len(hits) - 15} kết quả khác, thu hẹp từ khoá)" if len(hits) > 15 else "")


def run(hass, name: str, inp: dict, devs: dict, full: bool, added: list) -> str:
    inp = inp if isinstance(inp, dict) else {}
    if name == "get_states":
        return get_states(hass, inp, devs)
    return tim_thiet_bi(hass, inp, devs, full, added)
