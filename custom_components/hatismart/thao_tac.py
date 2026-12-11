"""Thao tác gốc của quản gia chạy TRONG CẦU (1.31) — gói kỹ năng văn phòng (ky_nang.py) chỉ được ghép các thao tác này.

  get_states / tim_thiet_bi   xem ai_cong_cu.py (chỉ đọc)
  tim_nhac                    xem nhac.py (chỉ đọc)
  lich_su       chỉ đọc: thay đổi trạng thái của thiết bị trong N giờ qua (bộ ghi recorder của HA) + tóm tắt:
                bật bao lâu / bao nhiêu lần, số đo thấp nhất / cao nhất / trung bình. Chỉ thiết bị người dùng được phép.
  ghi_nho       ghi một điều cần nhớ về người đang nói (mặc định) hoặc cả nhà (chỉ quản trị) — lưu trong kho của cầu
  doc_ghi_nho   đọc các điều đã nhớ (của người đang nói + cả nhà)
  quen_ghi_nho  xoá một điều đã nhớ (theo số thứ tự / từ khoá) — người thường chỉ xoá được của mình
Không thao tác nào gọi dịch vụ điều khiển thiết bị: điều khiển vẫn do app làm (kiểm quyền, hỏi lại việc nhạy cảm).
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

from homeassistant.helpers.storage import Store

from . import ai_cong_cu, nhac

_VN = timezone(timedelta(hours=7))
_ON = ai_cong_cu._ON
MAX_GIO = 24 * 7
MAX_TB = 8
MAX_DONG = 40
MAX_NHO = 30          # mỗi người / cả nhà
MAX_DO_DAI = 300
_KHO = "hatismart_ghi_nho"


class Ctx:
    """Ngữ cảnh một lượt hỏi: thiết bị được phép, vai, người đang nói."""

    def __init__(self, devs: dict, full: bool, added: list, user) -> None:
        self.devs, self.full, self.added, self.user = devs, full, added, user


def _dump(o) -> str:
    return json.dumps(o, ensure_ascii=False, default=str)


def _gio(ts) -> str:
    return datetime.fromtimestamp(ts, _VN).strftime("%d/%m %H:%M")


def _thoi_luong(giay: float) -> str:
    p = int(giay // 60)
    return f"{p // 60} giờ {p % 60} phút" if p >= 60 else f"{p} phút"


# ---------- lịch sử ----------

async def lich_su(hass, inp: dict, ctx: Ctx) -> str:
    from homeassistant.components.recorder import get_instance, history

    ids = [str(i) for i in (inp.get("entity_ids") or []) if isinstance(i, str)][:MAX_TB]
    if not ids:
        return "Cần entity_ids (dùng tim_thiet_bi để tìm trước)"
    cam = [i for i in ids if i not in ctx.devs]
    ids = [i for i in ids if i in ctx.devs]
    if not ids:
        return _dump({"loi": "không có quyền xem các thiết bị này", "entity_ids": cam})
    now = datetime.now(timezone.utc)
    try:
        gio = float(inp.get("gio") or 24)
    except (TypeError, ValueError):
        gio = 24
    gio = max(0.25, min(MAX_GIO, gio))
    den = now
    if inp.get("den_gio_truoc"):
        try:
            den = now - timedelta(hours=max(0.0, min(MAX_GIO, float(inp["den_gio_truoc"]))))
        except (TypeError, ValueError):
            pass
    tu = den - timedelta(hours=gio)

    def doc():
        return history.get_significant_states(hass, tu, den, entity_ids=ids, include_start_time_state=True,
                                              significant_changes_only=False, minimal_response=False, no_attributes=True)

    try:
        data = await get_instance(hass).async_add_executor_job(doc)
    except Exception as e:  # noqa: BLE001
        return _dump({"loi": f"không đọc được lịch sử: {str(e)[:120]}"})

    out = []
    for eid in ids:
        sts = [s for s in (data.get(eid) or []) if s.state not in ("unknown",)]
        d = ctx.devs.get(eid) or {}
        o = {"entity_id": eid, "ten": d.get("name") or eid, "tu": _gio(tu.timestamp()), "den": _gio(den.timestamp())}
        if not sts:
            o["ghi_chu"] = "không có thay đổi nào được ghi lại trong khoảng này"
            out.append(o)
            continue
        so = [ai_cong_cu._num(s.state) for s in sts]
        if all(v is not None for v in so) and not eid.startswith(("light.", "switch.", "fan.", "climate.", "cover.")):
            vals = [v for v in so if v is not None]
            o["so_do"] = {"thap_nhat": round(min(vals), 2), "cao_nhat": round(max(vals), 2),
                          "trung_binh": round(sum(vals) / len(vals), 2), "moi_nhat": round(vals[-1], 2), "so_lan_ghi": len(vals)}
            lo = min(range(len(vals)), key=lambda i: vals[i])
            hi = max(range(len(vals)), key=lambda i: vals[i])
            o["so_do"]["luc_thap_nhat"] = _gio(sts[lo].last_changed.timestamp())
            o["so_do"]["luc_cao_nhat"] = _gio(sts[hi].last_changed.timestamp())
        else:
            bat, lan, truoc = 0.0, 0, None
            for i, s in enumerate(sts):
                dang_bat = s.state in _ON
                bd = max(s.last_changed, tu)
                kt = sts[i + 1].last_changed if i + 1 < len(sts) else den
                if dang_bat:
                    bat += max(0.0, (kt - bd).total_seconds())
                    if truoc is not None and truoc not in _ON:
                        lan += 1
                truoc = s.state
            o["tom_tat"] = {"tong_thoi_gian_bat": _thoi_luong(bat), "so_lan_bat": lan + (1 if sts[0].state in _ON else 0)}
            o["thay_doi"] = [f"{_gio(s.last_changed.timestamp())} → {s.state}" for s in sts][-MAX_DONG:]
            if len(sts) > MAX_DONG:
                o["ghi_chu"] = f"chỉ hiện {MAX_DONG} thay đổi gần nhất / {len(sts)}"
        out.append(o)
    if cam:
        out.append({"loi": "không có quyền xem", "entity_ids": cam})
    return _dump(out)


# ---------- ghi nhớ ----------

def _kho(hass) -> Store:
    s = hass.data.get(_KHO)
    if s is None:
        s = hass.data[_KHO] = Store(hass, 1, "hatismart.ghi_nho")
    return s


async def _doc(hass) -> dict:
    return (await _kho(hass).async_load()) or {}


def _ai(user) -> str:
    return user.id if user else "?"


async def ghi_nho(hass, inp: dict, ctx: Ctx) -> str:
    nd = " ".join(str(inp.get("noi_dung") or "").split())[:MAX_DO_DAI]
    if len(nd) < 3:
        return "Cần noi_dung (điều cần nhớ)"
    ca_nha = bool(inp.get("ca_nha"))
    if ca_nha and not (ctx.user and ctx.user.is_admin):
        return "Chỉ quản trị nhà được ghi điều nhớ chung cho cả nhà; đã không ghi. Có thể ghi cho riêng người này."
    data = await _doc(hass)
    k = "_nha" if ca_nha else _ai(ctx.user)
    ds = data.setdefault(k, [])
    if any(x["noi_dung"].lower() == nd.lower() for x in ds):
        return "Điều này đã nhớ rồi"
    ds.append({"noi_dung": nd, "luc": int(time.time()), "nguoi": ctx.user.name if ctx.user else ""})
    del ds[:-MAX_NHO]
    await _kho(hass).async_save(data)
    return f"Đã nhớ ({'cả nhà' if ca_nha else 'riêng người này'}): {nd}"


async def danh_sach(hass, user) -> list[dict]:
    data = await _doc(hass)
    out = [{"so": i + 1, "pham_vi": "riêng", "noi_dung": x["noi_dung"]} for i, x in enumerate(data.get(_ai(user), []))]
    n = len(out)
    out += [{"so": n + i + 1, "pham_vi": "cả nhà", "noi_dung": x["noi_dung"]} for i, x in enumerate(data.get("_nha", []))]
    return out


async def doc_ghi_nho(hass, inp: dict, ctx: Ctx) -> str:
    ds = await danh_sach(hass, ctx.user)
    return _dump(ds) if ds else "Chưa nhớ điều gì"


async def quen_ghi_nho(hass, inp: dict, ctx: Ctx) -> str:
    data = await _doc(hass)
    rieng, nha = data.get(_ai(ctx.user), []), data.get("_nha", [])
    so, tk = inp.get("so"), str(inp.get("tu_khoa") or "").lower().strip()
    chon = None
    if isinstance(so, (int, float)) and 1 <= int(so) <= len(rieng) + len(nha):
        i = int(so) - 1
        chon = ("r", i) if i < len(rieng) else ("n", i - len(rieng))
    elif tk:
        for i, x in enumerate(rieng):
            if tk in x["noi_dung"].lower():
                chon = ("r", i)
                break
        else:
            for i, x in enumerate(nha):
                if tk in x["noi_dung"].lower():
                    chon = ("n", i)
                    break
    if chon is None:
        return "Không tìm thấy điều cần quên (dùng doc_ghi_nho để xem số thứ tự)"
    if chon[0] == "n" and not (ctx.user and ctx.user.is_admin):
        return "Điều này là của cả nhà, chỉ quản trị được xoá"
    ds = rieng if chon[0] == "r" else nha
    bo = ds.pop(chon[1])
    await _kho(hass).async_save(data)
    return f"Đã quên: {bo['noi_dung']}"


async def loi_nhac(hass, user) -> str | None:
    """Khối <ghi_nho> đưa vào lời dặn mỗi lượt (ngắn)."""
    ds = await danh_sach(hass, user)
    if not ds:
        return None
    dong = "\n".join(f"- ({x['pham_vi']}) {x['noi_dung']}" for x in ds)
    return ("<ghi_nho>\nNhững điều người dùng đã nhờ nhớ — tự áp dụng khi liên quan (vd nhiệt độ ưa thích khi bật điều hoà), "
            f"không cần nhắc lại trừ khi được hỏi:\n{dong}\n</ghi_nho>")


# ---------- điều phối ----------

async def chay(hass, thao_tac: str, inp: dict, ctx: Ctx) -> str:
    inp = inp if isinstance(inp, dict) else {}
    if thao_tac in ("get_states", "tim_thiet_bi"):
        return ai_cong_cu.run(hass, thao_tac, inp, ctx.devs, ctx.full, ctx.added)
    if thao_tac == "tim_nhac":
        return await nhac.tim(hass, inp)
    if thao_tac == "lich_su":
        return await lich_su(hass, inp, ctx)
    if thao_tac == "ghi_nho":
        return await ghi_nho(hass, inp, ctx)
    if thao_tac == "doc_ghi_nho":
        return await doc_ghi_nho(hass, inp, ctx)
    if thao_tac == "quen_ghi_nho":
        return await quen_ghi_nho(hass, inp, ctx)
    return f"Thao tác {thao_tac} không có trong cầu"
