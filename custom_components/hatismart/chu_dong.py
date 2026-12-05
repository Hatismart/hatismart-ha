"""Quản gia chủ động: cầu tự để ý trong nhà, thấy chuyện đáng báo thì nhắn trước cho app Hatismart Pro (kèm nút trả lời nhanh).

Chạy hoàn toàn trên máy nhà khách (không cần internet để phát hiện, không tốn AI). Câu nhắn theo hồ sơ quản gia
(quan_gia.py: tên, xưng, cách gọi từng người). Mặc định TẮT — chủ nhà bật trong app (Quản gia › Quản gia nhắc gì).

Quy tắc giai đoạn 1:
  khan_cap          khói / gas / CO / rò nước / an toàn → báo ngay mức khẩn cho mọi máy
  cua_mo_lau        cửa / cửa sổ / cổng mở quá N phút (mỗi lần mở báo 1 lần; "nhắc lại sau" được)
  quen_tat_khi_vang mọi người ra khỏi nhà hoặc bật an ninh toàn bộ (Vắng nhà) mà còn đèn / điều hoà / quạt / loa → hỏi tắt hết
  dieu_hoa_cua_mo   điều hoà đang chạy mà cửa / cửa sổ cùng phòng mở quá N phút → hỏi tắt điều hoà
  chua_bat_an_ninh  đến giờ (mặc định 23:00) mà chưa khu vực an ninh nào bật → nhắc
  pin_yeu           cảm biến pin dưới ngưỡng → gộp 1 tin lúc 9:00 (mỗi cảm biến nhắc lại sau 7 ngày)

Chống làm phiền: giờ yên tĩnh (trừ khẩn cấp, cửa mở lâu, chưa bật an ninh), mỗi chuyện chỉ báo một lần,
tối đa 20 tin thường / ngày. Không bao giờ có nút mở khoá cửa hay tắt an ninh.

GET  /api/hatismart/quan-gia/chu-dong          → cài đặt + danh sách quy tắc + máy nhận (mọi người dùng)
POST /api/hatismart/quan-gia/chu-dong          → lưu cài đặt (quản trị)
POST /api/hatismart/quan-gia/chu-dong/thu      {"quy_tac"} → gửi tin thử tới máy của chính người bấm (quản trị)
POST /api/hatismart/quan-gia/tra-loi           {"id", "hanh_dong"} → làm theo nút trả lời (mọi người dùng đã đăng nhập)
"""
from __future__ import annotations

import logging
import secrets
import time
from datetime import timedelta

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util, slugify

from . import quan_gia
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
KEY = f"{DOMAIN}_chu_dong"
APP_IDS = {"com.iknx.smarthome"}
CATEGORY = "quan-gia"
MAX_PER_DAY = 20
HOI_TTL = 24 * 3600

QUY_TAC = {
    "khan_cap": {"ten": "Báo động khẩn (khói, gas, rò nước)", "mo_ta": "Báo ngay, kêu cả khi điện thoại để im lặng", "bat": True},
    "cua_mo_lau": {"ten": "Cửa mở quá lâu", "mo_ta": "Cửa, cửa sổ, cổng mở quá số phút", "bat": True, "phut": 10},
    "quen_tat_khi_vang": {"ten": "Đi vắng còn quên đèn, điều hoà", "mo_ta": "Cả nhà ra ngoài hoặc bật Vắng nhà mà còn thiết bị bật", "bat": True},
    "dieu_hoa_cua_mo": {"ten": "Điều hoà bật mà cửa mở", "mo_ta": "Cùng phòng, cửa mở quá số phút", "bat": True, "phut": 5},
    "chua_bat_an_ninh": {"ten": "Tối muộn chưa bật an ninh", "mo_ta": "Nhắc vào giờ đặt", "bat": True, "gio": "23:00"},
    "pin_yeu": {"ten": "Cảm biến sắp hết pin", "mo_ta": "Gộp một tin buổi sáng", "bat": True, "nguong": 20, "gio": "09:00"},
}
KHONG_IM_LANG = {"khan_cap", "cua_mo_lau", "chua_bat_an_ninh"}
MAC_DINH = {"bat": False, "im_lang": {"tu": "23:30", "den": "06:00"}, "quy_tac": {}}

DC_KHAN = {"smoke": "phát hiện khói", "gas": "phát hiện rò gas", "carbon_monoxide": "phát hiện khí CO",
           "moisture": "phát hiện rò nước", "safety": "báo không an toàn"}
DC_CUA = {"door", "window", "garage_door", "opening"}
TAT_DUOC = ("light", "climate", "fan", "media_player")
TEN_LOAI = {"light": "đèn", "climate": "điều hoà", "fan": "quạt", "media_player": "loa/TV"}
DANG_TAT = {"off", "unavailable", "unknown", "idle", "standby", "paused", "closed"}


def _gio(s, mac_dinh: str) -> tuple[int, int]:
    for v in (s, mac_dinh):
        try:
            h, m = (int(x) for x in str(v).split(":"))
            if 0 <= h < 24 and 0 <= m < 60:
                return h, m
        except (ValueError, TypeError):
            continue
    return 0, 0


def kiem_cai_dat(body: dict) -> dict:
    out = {"bat": bool(body.get("bat")), "im_lang": {}, "quy_tac": {}}
    il = body.get("im_lang") or {}
    for k, md in (("tu", "23:30"), ("den", "06:00")):
        h, m = _gio(il.get(k), md)
        out["im_lang"][k] = f"{h:02d}:{m:02d}"
    for qid, mau in QUY_TAC.items():
        q = (body.get("quy_tac") or {}).get(qid) or {}
        r = {"bat": bool(q.get("bat", mau["bat"]))}
        if "phut" in mau:
            try:
                r["phut"] = max(1, min(240, int(q.get("phut", mau["phut"]))))
            except (ValueError, TypeError):
                r["phut"] = mau["phut"]
        if "nguong" in mau:
            try:
                r["nguong"] = max(5, min(50, int(q.get("nguong", mau["nguong"]))))
            except (ValueError, TypeError):
                r["nguong"] = mau["nguong"]
        if "gio" in mau:
            h, m = _gio(q.get("gio"), mau["gio"])
            r["gio"] = f"{h:02d}:{m:02d}"
        out["quy_tac"][qid] = r
    return out


def _hoa_dau(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


def _ds(ten: list[str], toi_da: int = 4) -> str:
    ten = [t for t in ten if t]
    if len(ten) <= toi_da:
        return ", ".join(ten)
    return ", ".join(ten[:toi_da]) + f" và {len(ten) - toi_da} chỗ khác"


class ChuDong:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.store = Store(hass, 1, f"{DOMAIN}.chu_dong")
        self.hoi: dict[str, dict] = {}          # tin đang chờ trả lời
        self.da_bao: dict[str, float] = {}      # khoá sự việc → lúc báo (mỗi chuyện báo 1 lần)
        self.dem: dict[str, int] = {}           # ngày → số tin thường đã gửi
        self._unsubs: list = []
        self._cho_vang = None

    # ---------- lưu ----------
    async def load(self) -> None:
        s = await self.store.async_load() or {}
        now = time.time()
        self.hoi = {k: v for k, v in (s.get("hoi") or {}).items() if now - v.get("luc", 0) < HOI_TTL}
        self.da_bao = {k: v for k, v in (s.get("da_bao") or {}).items() if now - v < 8 * 86400}
        self.dem = s.get("dem") or {}

    def _save(self) -> None:
        self.store.async_delay_save(lambda: {"hoi": self.hoi, "da_bao": self.da_bao, "dem": self.dem}, 5)

    # ---------- cài đặt ----------
    def _d(self):
        return self.hass.data.get(DOMAIN)

    @property
    def cai_dat(self) -> dict:
        d = self._d()
        return kiem_cai_dat({**MAC_DINH, **((d.config.get("chu_dong") if d else None) or {})})

    def _q(self, qid: str) -> dict | None:
        c = self.cai_dat
        if not c["bat"]:
            return None
        q = c["quy_tac"].get(qid) or {}
        return q if q.get("bat") else None

    @property
    def ho_so(self) -> dict:
        d = self._d()
        return {**quan_gia.MAC_DINH, **((d.config.get("quan_gia") if d else None) or {})}

    # ---------- máy nhận ----------
    def may_nhan(self, user_id: str | None = None) -> list[dict]:
        """Điện thoại cài app Hatismart Pro đã đăng ký thông báo với HA (integration mobile_app)."""
        out = []
        for e in self.hass.config_entries.async_entries("mobile_app"):
            data = e.data or {}
            if data.get("app_id") not in APP_IDS:
                continue
            svc = "mobile_app_" + slugify(data.get("device_name") or "")
            if not self.hass.services.has_service("notify", svc):
                continue
            if user_id and data.get("user_id") != user_id:
                continue
            out.append({"dich_vu": svc, "ten_may": data.get("device_name") or "", "user_id": data.get("user_id")})
        return out

    async def _ten_nguoi(self, user_id: str | None) -> str:
        if not user_id:
            return ""
        u = await self.hass.auth.async_get_user(user_id)
        return u.name if u and u.name else ""

    # ---------- gửi ----------
    def _im_lang(self) -> bool:
        il = self.cai_dat["im_lang"]
        n = dt_util.now()
        cur = n.hour * 60 + n.minute
        a = _gio(il["tu"], "23:30")
        b = _gio(il["den"], "06:00")
        s, e = a[0] * 60 + a[1], b[0] * 60 + b[1]
        return (s <= cur < e) if s < e else (cur >= s or cur < e)

    async def gui(self, qid: str, noi_dung, *, hanh_dong: list[dict] | None = None, kiem: list[str] | None = None,
                  muc: str = "time-sensitive", user_id: str | None = None, thu: bool = False) -> str | None:
        """noi_dung: hàm (goi, xung) → câu nhắn, để gọi đúng từng người. hanh_dong: [{id, title, loai, ...}]."""
        from . import notify_log

        if not thu and qid not in KHONG_IM_LANG and muc != "critical" and self._im_lang():
            return None
        ngay = dt_util.now().strftime("%Y-%m-%d")
        if not thu and muc != "critical":
            if self.dem.get(ngay, 0) >= MAX_PER_DAY:
                return None
            self.dem = {ngay: self.dem.get(ngay, 0) + 1}
        p = self.ho_so
        xung = p.get("xung") or "em"
        nid = secrets.token_hex(6)
        hanh_dong = hanh_dong or []
        nut = [{"action": h["id"], "title": h["title"], **({"fg": True} if h.get("loai") == "mo_app" else {})} for h in hanh_dong]
        chung = noi_dung(p.get("goi_mac_dinh") or "anh/chị", xung)
        item = {"id": nid, "time": time.time(), "category": CATEGORY, "level": muc, "title": p.get("ten") or "Quản gia",
                "message": ("(Tin thử) " if thu else "") + chung, "icon": "quan-gia",
                "actions": [{"title": h["title"], "url": f"hatismart://quan-gia/{nid}/{h['id']}"} for h in hanh_dong],
                "extra": {"quy_tac": qid, "nut": nut}}
        log = self.hass.data.get(notify_log.KEY)
        if log is not None:
            await log.add(item)
        if hanh_dong:
            self.hoi[nid] = {"luc": time.time(), "quy_tac": qid, "kiem": kiem or [], "hanh_dong": {h["id"]: h for h in hanh_dong},
                             "noi_dung": chung, "muc": muc}
            self._save()
        push = {"interruption-level": muc}
        if muc == "critical":
            push["sound"] = {"name": "default", "critical": 1, "volume": 1.0}
        for m in self.may_nhan(user_id):
            goi = quan_gia.cach_goi(p, await self._ten_nguoi(m["user_id"]))
            data = {"group": CATEGORY, "url": f"hatismart://inbox/{nid}", "push": push}
            if nut:
                data["actions"] = nut
            self.hass.async_create_task(self.hass.services.async_call("notify", m["dich_vu"], {
                "title": item["title"], "message": ("(Tin thử) " if thu else "") + noi_dung(goi, xung), "data": data}))
        _LOGGER.info("Quản gia chủ động [%s]: %s", qid, chung)
        return nid

    # ---------- tiện ích trạng thái ----------
    def _ten(self, s) -> str:
        return str(s.attributes.get("friendly_name") or s.entity_id)

    def _khu(self, entity_id: str) -> str | None:
        ent = er.async_get(self.hass).async_get(entity_id)
        if not ent:
            return None
        if ent.area_id:
            return ent.area_id
        if ent.device_id:
            dev = dr.async_get(self.hass).async_get(ent.device_id)
            return dev.area_id if dev else None
        return None

    def _ten_khu(self, area_id: str | None) -> str:
        a = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        return a.name if a else ""

    def _an_ninh(self) -> list:
        return [s for s in self.hass.states.async_all("automation")
                if str(s.attributes.get("id") or "").startswith("hatismart_security_")]

    def _dang_bat(self) -> list:
        out = []
        for dom in TAT_DUOC:
            for s in self.hass.states.async_all(dom):
                if s.state in DANG_TAT:
                    continue
                if dom == "media_player" and s.state not in ("playing", "on"):
                    continue
                out.append(s)
        return out

    # ---------- quy tắc theo sự kiện ----------
    @callback
    def _on_state(self, event) -> None:
        eid: str = event.data.get("entity_id", "")
        new, old = event.data.get("new_state"), event.data.get("old_state")
        if new is None:
            return
        if eid.startswith("binary_sensor.") and new.state == "on" and old is not None and old.state == "off":
            dc = new.attributes.get("device_class")
            if dc in DC_KHAN and self._q("khan_cap"):
                self.hass.async_create_task(self._khan_cap(new, dc))
        elif eid.startswith("person.") and new.state != "home" and old is not None and old.state == "home":
            self._hen_vang()
        elif eid.startswith("automation.") and new.state == "on" and old is not None and old.state == "off" \
                and str(new.attributes.get("id") or "").startswith("hatismart_security_"):
            self._hen_vang()

    async def _khan_cap(self, s, dc: str) -> None:
        khu = self._ten_khu(self._khu(s.entity_id))
        noi = f"{self._ten(s)}{(' (' + khu + ')') if khu else ''} {DC_KHAN[dc]}"
        await self.gui("khan_cap", lambda goi, xung: f"{_hoa_dau(goi)} ơi, KHẨN: {noi} lúc {dt_util.now():%H:%M}! "
                       f"{_hoa_dau(goi)} kiểm tra ngay giúp {xung} nhé.",
                       hanh_dong=[{"id": "mo", "title": "Mở app", "loai": "mo_app"}], muc="critical")

    @callback
    def _hen_vang(self) -> None:
        """Ra khỏi nhà / bật an ninh: chờ 2 phút (người ra cửa còn đang tắt dở) rồi mới kiểm."""
        if not self._q("quen_tat_khi_vang"):
            return
        if self._cho_vang:
            self._cho_vang()
        self._cho_vang = async_call_later(self.hass, 120, self._kiem_vang)

    async def _kiem_vang(self, _now=None) -> None:
        self._cho_vang = None
        if not self._q("quen_tat_khi_vang"):
            return
        persons = self.hass.states.async_all("person")
        co_nguoi = [p for p in persons if p.state not in ("unknown", "unavailable")]
        ca_nha_di = bool(co_nguoi) and all(p.state != "home" for p in co_nguoi)
        an = self._an_ninh()
        vang_nha = bool(an) and all(a.state == "on" for a in an)
        if not (ca_nha_di or vang_nha):
            return
        await self._hoi_tat(self._dang_bat(), "nha_vang", ly_do="nhà mình không có ai" if ca_nha_di else "nhà mình đang bật Vắng nhà")

    async def _hoi_tat(self, con_bat: list, khoa: str, ly_do: str, thu: bool = False, user_id: str | None = None) -> None:
        if not con_bat:
            return
        k = f"{khoa}:{int(time.time() // 1800)}"
        if not thu and k in self.da_bao:
            return
        dem: dict[str, int] = {}
        khu: list[str] = []
        for s in con_bat:
            dom = s.entity_id.split(".")[0]
            dem[dom] = dem.get(dom, 0) + 1
            t = self._ten_khu(self._khu(s.entity_id))
            if t and t not in khu:
                khu.append(t)
        loai = ", ".join(f"{n} {TEN_LOAI[d]}" for d, n in dem.items())
        o_dau = f" ở {_ds(khu, 3)}" if khu else ""
        ids = [s.entity_id for s in con_bat]
        nid = await self.gui("quen_tat_khi_vang",
                       lambda goi, xung: f"{_hoa_dau(goi)} ơi, {ly_do} mà còn bật {loai}{o_dau}. {_hoa_dau(xung)} tắt hết giúp {goi} nhé?",
                       hanh_dong=[{"id": "tat", "title": "Tắt hết", "loai": "tat", "entities": ids},
                                  {"id": "giu", "title": "Để nguyên", "loai": "bo_qua"}],
                       kiem=ids, thu=thu, user_id=user_id)
        if nid and not thu:
            self.da_bao[k] = time.time()
            self._save()

    # ---------- quy tắc theo giờ (mỗi phút) ----------
    async def _tick(self, _now=None) -> None:
        try:
            if not self.cai_dat["bat"]:
                return
            now = dt_util.utcnow()
            loc = dt_util.now()
            hhmm = f"{loc.hour:02d}:{loc.minute:02d}"
            q = self._q("cua_mo_lau")
            if q:
                for s in self._cua_mo(q["phut"], now):
                    k = f"cua:{s.entity_id}:{s.last_changed.isoformat()}"
                    if k in self.da_bao:
                        continue
                    if await self._bao_cua(s, now):
                        self.da_bao[k] = time.time()
                        self._save()
            q = self._q("dieu_hoa_cua_mo")
            if q:
                await self._dieu_hoa_cua(q["phut"], now)
            q = self._q("chua_bat_an_ninh")
            if q and q["gio"] == hhmm:
                k = f"an_ninh:{loc:%Y-%m-%d}"
                if k not in self.da_bao and await self._nhac_an_ninh():
                    self.da_bao[k] = time.time()
            q = self._q("pin_yeu")
            if q and q["gio"] == hhmm:
                await self._pin_yeu(q["nguong"])
            self._don()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Quản gia chủ động: lỗi khi kiểm định kỳ")

    def _cua_mo(self, phut: int, now) -> list:
        return [s for s in self.hass.states.async_all("binary_sensor")
                if s.state == "on" and s.attributes.get("device_class") in DC_CUA
                and now - s.last_changed >= timedelta(minutes=phut)]

    async def _bao_cua(self, s, now, thu: bool = False, user_id: str | None = None) -> str | None:
        phut = max(1, int((now - s.last_changed).total_seconds() // 60))
        khu = self._ten_khu(self._khu(s.entity_id))
        ten = self._ten(s) + (f" ({khu})" if khu and khu.lower() not in self._ten(s).lower() else "")
        return await self.gui("cua_mo_lau", lambda goi, xung: f"{_hoa_dau(goi)} ơi, {ten} mở được {phut} phút rồi ạ. "
                       f"{_hoa_dau(goi)} xem có cần đóng không nhé.",
                       hanh_dong=[{"id": "biet", "title": "Biết rồi", "loai": "bo_qua"},
                                  {"id": "nhac", "title": "Nhắc lại sau 15 phút", "loai": "nhac_lai", "phut": 15}],
                       kiem=[s.entity_id], thu=thu, user_id=user_id)

    async def _dieu_hoa_cua(self, phut: int, now) -> None:
        mo = {}
        for s in self._cua_mo(phut, now):
            a = self._khu(s.entity_id)
            if a:
                mo.setdefault(a, s)
        if not mo:
            return
        for c in self.hass.states.async_all("climate"):
            if c.state in DANG_TAT:
                continue
            a = self._khu(c.entity_id)
            if not a or a not in mo:
                continue
            cua = mo[a]
            k = f"dh:{c.entity_id}:{cua.entity_id}:{cua.last_changed.isoformat()}"
            if k in self.da_bao:
                continue
            khu = self._ten_khu(a)
            nid = await self.gui("dieu_hoa_cua_mo",
                           lambda goi, xung, c=c, cua=cua, khu=khu: f"{_hoa_dau(goi)} ơi, điều hoà {khu or self._ten(c)} đang chạy mà "
                           f"{self._ten(cua)} vẫn mở. {_hoa_dau(xung)} tắt điều hoà cho đỡ tốn điện nhé?",
                           hanh_dong=[{"id": "tat", "title": "Tắt điều hoà", "loai": "tat", "entities": [c.entity_id]},
                                      {"id": "giu", "title": "Để nguyên", "loai": "bo_qua"}],
                           kiem=[c.entity_id])
            if nid:
                self.da_bao[k] = time.time()
                self._save()

    async def _nhac_an_ninh(self, thu: bool = False, user_id: str | None = None) -> str | None:
        an = self._an_ninh()
        if not an or (any(a.state == "on" for a in an) and not thu):
            return "khong_can"
        return await self.gui("chua_bat_an_ninh", lambda goi, xung: f"{_hoa_dau(goi)} ơi, khuya rồi mà nhà mình chưa bật an ninh. "
                       f"{_hoa_dau(goi)} bật chế độ Ban đêm trước khi ngủ nhé.",
                       hanh_dong=[{"id": "mo", "title": "Mở An ninh", "loai": "mo_app"},
                                  {"id": "giu", "title": "Để sau", "loai": "bo_qua"}], thu=thu, user_id=user_id)

    async def _pin_yeu(self, nguong: int, thu: bool = False, user_id: str | None = None) -> None:
        reg = er.async_get(self.hass)
        yeu = []
        for s in self.hass.states.async_all("sensor"):
            if s.attributes.get("device_class") != "battery":
                continue
            ent = reg.async_get(s.entity_id)
            if ent and ent.platform == "mobile_app":
                continue
            try:
                v = float(s.state)
            except (ValueError, TypeError):
                continue
            if v < nguong and (thu or f"pin:{s.entity_id}" not in self.da_bao):
                yeu.append((s, int(v)))
        if not yeu:
            return
        ten = _ds([self._ten(s).replace(" Battery", "").replace(" battery", "") + f" ({v}%)" for s, v in yeu])
        nid = await self.gui("pin_yeu", lambda goi, xung: f"{_hoa_dau(goi)} ơi, {ten} sắp hết pin. {_hoa_dau(xung)} báo bên kỹ thuật "
                             f"Hatismart qua thay giúp {goi} nhé.",
                             hanh_dong=[{"id": "biet", "title": "Biết rồi", "loai": "bo_qua"}], muc="active", thu=thu, user_id=user_id)
        if nid and not thu:
            for s, _ in yeu:
                self.da_bao[f"pin:{s.entity_id}"] = time.time()
            self._save()

    def _don(self) -> None:
        now = time.time()
        self.hoi = {k: v for k, v in self.hoi.items() if now - v["luc"] < HOI_TTL}
        self.da_bao = {k: v for k, v in self.da_bao.items() if now - v < (8 * 86400 if k.startswith("pin:") else 86400)}
        for k in [k for k, v in self.da_bao.items() if k.startswith("pin:") and now - v >= 7 * 86400]:
            self.da_bao.pop(k, None)

    # ---------- trả lời ----------
    async def tra_loi(self, nid: str, aid: str, user) -> tuple[int, dict]:
        from . import notify_log

        h = self.hoi.get(nid)
        if not h:
            return 404, {"error": "tin này đã cũ hoặc đã được trả lời"}
        a = h["hanh_dong"].get(aid)
        if not a:
            return 400, {"error": "nút không hợp lệ"}
        p = self.ho_so
        xung = p.get("xung") or "em"
        goi = quan_gia.cach_goi(p, user.name if user else "")
        loai = a.get("loai")
        if loai == "tat":
            ids = [e for e in a.get("entities") or [] if e.split(".")[0] in TAT_DUOC]
            con = [e for e in ids if (s := self.hass.states.get(e)) and s.state not in DANG_TAT]
            if con:
                await self.hass.services.async_call("homeassistant", "turn_off", {"entity_id": con}, blocking=False,
                                                    context=Context(user_id=user.id if user else None))
            loi = f"Dạ {xung} tắt rồi ạ." if con else f"Dạ các thiết bị đã tắt từ trước rồi ạ."
        elif loai == "nhac_lai":
            phut = int(a.get("phut") or 15)
            kiem, noi, qid = list(h.get("kiem") or []), h["noi_dung"], h["quy_tac"]

            async def nhac(_now=None):
                con = [e for e in kiem if (s := self.hass.states.get(e)) and s.state not in DANG_TAT]
                if kiem and not con:
                    return
                await self.gui(qid, lambda g, x: f"{_hoa_dau(x)} nhắc lại: " + noi, hanh_dong=list(h["hanh_dong"].values()), kiem=kiem)
            async_call_later(self.hass, phut * 60, nhac)
            loi = f"Dạ, {phut} phút nữa {xung} nhắc lại ạ."
        elif loai == "mo_app":
            loi = ""
        else:
            loi = "Dạ vâng ạ."
        self.hoi.pop(nid, None)
        self._save()
        log = self.hass.data.get(notify_log.KEY)
        if log is not None:
            for it in log.items:
                if it.get("id") == nid:
                    it.setdefault("extra", {})["tra_loi"] = {"nut": aid, "title": a.get("title"), "nguoi": user.name if user else "",
                                                           "luc": time.time(), "loi": loi}
                    log.store.async_delay_save(lambda: {"items": log.items}, 2)
                    break
        return 200, {"ok": True, "loi": loi, "goi": goi}

    # ---------- thử ----------
    async def thu(self, qid: str, user) -> str:
        uid = user.id if user else None
        if not self.may_nhan(uid):
            return "Máy của bạn chưa bật thông báo Hatismart (Thêm › Thông báo › Kết nối)"
        now = dt_util.utcnow()
        if qid == "khan_cap":
            await self.gui("khan_cap", lambda goi, xung: f"{_hoa_dau(goi)} ơi, KHẨN: cảm biến khói phòng bếp phát hiện khói lúc "
                           f"{dt_util.now():%H:%M}! {_hoa_dau(goi)} kiểm tra ngay giúp {xung} nhé.",
                           hanh_dong=[{"id": "mo", "title": "Mở app", "loai": "mo_app"}], muc="critical", thu=True, user_id=uid)
        elif qid == "cua_mo_lau":
            cua = sorted(self._cua_mo(0, now), key=lambda s: s.last_changed) or \
                  [s for s in self.hass.states.async_all("binary_sensor") if s.attributes.get("device_class") in DC_CUA]
            if not cua:
                return "Nhà chưa có cảm biến cửa"
            await self._bao_cua(cua[0], now, thu=True, user_id=uid)
        elif qid in ("quen_tat_khi_vang", "dieu_hoa_cua_mo"):
            con = self._dang_bat() if qid == "quen_tat_khi_vang" else [c for c in self.hass.states.async_all("climate") if c.state not in DANG_TAT]
            if not con:
                return "Hiện không có thiết bị nào đang bật"
            await self._hoi_tat(con, "thu", ly_do="nhà mình đang bật Vắng nhà", thu=True, user_id=uid)
        elif qid == "chua_bat_an_ninh":
            if not self._an_ninh():
                return "Nhà chưa cài an ninh trong app"
            await self._nhac_an_ninh(thu=True, user_id=uid)
        elif qid == "pin_yeu":
            await self._pin_yeu(max(self.cai_dat["quy_tac"]["pin_yeu"]["nguong"], 50), thu=True, user_id=uid)
        else:
            return "Không có quy tắc này"
        return ""

    # ---------- chạy ----------
    def start(self) -> None:
        self._unsubs.append(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._on_state))
        self._unsubs.append(async_track_time_interval(self.hass, self._tick, timedelta(minutes=1)))

    def stop(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs = []
        if self._cho_vang:
            self._cho_vang()


async def async_setup(hass: HomeAssistant) -> None:
    c = ChuDong(hass)
    await c.load()
    c.start()
    hass.data[KEY] = c


def async_unload(hass: HomeAssistant) -> None:
    c = hass.data.pop(KEY, None)
    if c:
        c.stop()


def _cd(request) -> ChuDong | None:
    return request.app["hass"].data.get(KEY)


class ChuDongView(HomeAssistantView):
    url = "/api/hatismart/quan-gia/chu-dong"
    name = "api:hatismart:quan_gia:chu_dong"

    async def get(self, request):
        c = _cd(request)
        if not c:
            return web.json_response({"error": "cầu chưa sẵn sàng"}, status=503)
        u = request.get("hass_user")
        return self.json({"cai_dat": c.cai_dat, "quy_tac": QUY_TAC,
                          "may_nhan": [{"ten_may": m["ten_may"], "cua_toi": bool(u and m["user_id"] == u.id)} for m in c.may_nhan()]})

    async def post(self, request):
        u = request.get("hass_user")
        if not (u and u.is_admin):
            return web.json_response({"error": "chỉ quản trị"}, status=403)
        c, d = _cd(request), request.app["hass"].data.get(DOMAIN)
        if not c or not d:
            return web.json_response({"error": "cầu chưa sẵn sàng"}, status=503)
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "dữ liệu sai"}, status=400)
        d.config["chu_dong"] = kiem_cai_dat(body if isinstance(body, dict) else {})
        await d.save()
        return self.json({"cai_dat": c.cai_dat})


class ThuView(HomeAssistantView):
    url = "/api/hatismart/quan-gia/chu-dong/thu"
    name = "api:hatismart:quan_gia:chu_dong:thu"

    async def post(self, request):
        u = request.get("hass_user")
        if not (u and u.is_admin):
            return web.json_response({"error": "chỉ quản trị"}, status=403)
        c = _cd(request)
        if not c:
            return web.json_response({"error": "cầu chưa sẵn sàng"}, status=503)
        try:
            qid = str((await request.json()).get("quy_tac") or "")
        except (ValueError, AttributeError):
            return web.json_response({"error": "dữ liệu sai"}, status=400)
        loi = await c.thu(qid, u)
        return self.json({"ok": not loi, "loi": loi})


class TraLoiView(HomeAssistantView):
    url = "/api/hatismart/quan-gia/tra-loi"
    name = "api:hatismart:quan_gia:tra_loi"

    async def post(self, request):
        c = _cd(request)
        if not c:
            return web.json_response({"error": "cầu chưa sẵn sàng"}, status=503)
        try:
            body = await request.json()
            nid, aid = str(body.get("id") or ""), str(body.get("hanh_dong") or "")
        except (ValueError, AttributeError):
            return web.json_response({"error": "dữ liệu sai"}, status=400)
        code, res = await c.tra_loi(nid, aid, request.get("hass_user"))
        return web.json_response(res, status=code)


VIEWS = [ChuDongView, ThuView, TraLoiView]
