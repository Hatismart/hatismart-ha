"""Ai ở nhà (1.30) — giống HomeKit: app Hatismart báo "vào" / "ra" vùng quanh nhà (iOS region monitoring), KHÔNG gửi toạ độ.

Bật theo nhà (quản trị POST {"bat": true}; mặc định tắt). Mỗi người (tài khoản HA + tên trong app) tự bật "chia sẻ" trong app.
Cầu giữ một thực thể device_tracker.hs_<tên> (home / not_home) cho mỗi người và gắn vào person của họ → zone.home đếm số người ở
nhà, tự động hoá "người đầu tiên về / người cuối rời", quản gia who_is_home dùng được ngay.
Chống nhảy: "vào" áp dụng ngay; "ra" chỉ áp dụng nếu sau 3 phút vẫn chưa có "vào" lại.
Lưu trên máy chủ nhà (.storage/hatismart_vi_tri): trạng thái hiện tại + lịch sử vào/ra 30 ngày. Không lưu vị trí ngoài nhà.

API (đăng nhập HA):
  GET  /api/hatismart/vi-tri?nguoi=…   → {"bat", "nha": {lat, lon, ban_kinh}, "toi": {...}, "thanh_vien": [...]}
  POST /api/hatismart/vi-tri {"nguoi", "su_kien": "vao"|"ra"|"tat"|"xoa", "thiet_bi"}   — người dùng báo cho chính mình
  POST /api/hatismart/vi-tri {"bat": true|false}                                   — quản trị bật/tắt cho cả nhà
"""
from __future__ import annotations

import hashlib
import logging
import time

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
SIGNAL_MOI = f"{DOMAIN}_vi_tri_moi"        # thêm thực thể cho người mới
SIGNAL_DOI = f"{DOMAIN}_vi_tri_doi"        # trạng thái đổi
CHO_RA = 180                                # giây chờ trước khi tính "đã ra khỏi nhà"
GIU_LICH_SU = 30 * 86400


def khoa(user, nguoi: str | None) -> str:
    n = (nguoi or "").strip().lower()[:60]
    return hashlib.sha1(f"{user.id if user else '?'}|{n}".encode()).hexdigest()[:12]


class ViTri:
    def __init__(self, hass: HomeAssistant):
        self.hass = hass
        self.store = Store(hass, 1, "hatismart_vi_tri")
        self.data: dict = {"bat": False, "nguoi": {}, "lich_su": []}
        self._cho: dict[str, callable] = {}

    async def load(self):
        self.data.update(await self.store.async_load() or {})

    @callback
    def save(self):
        cut = time.time() - GIU_LICH_SU
        self.data["lich_su"] = [x for x in self.data["lich_su"] if x["luc"] >= cut][-2000:]
        self.store.async_delay_save(lambda: self.data, 2)

    def nguoi(self, k): return self.data["nguoi"].get(k)

    async def bao(self, user, nguoi: str, su_kien: str, thiet_bi: str) -> dict:
        k = khoa(user, nguoi)
        p = self.data["nguoi"].get(k)
        if su_kien == "xoa":   # xoá hẳn: bản ghi, thực thể, liên kết person, lịch sử của mình
            self._huy_cho(k)
            if self.data["nguoi"].pop(k, None) is not None:
                ent = er.async_get(self.hass)
                if (eid := ent.async_get_entity_id("device_tracker", DOMAIN, f"vi_tri_{k}")):
                    try:
                        coll = self.hass.data["person"][1]
                        for x in list(coll.async_items()):
                            if eid in (x.get("device_trackers") or []):
                                await coll.async_update_item(x["id"], {"device_trackers": [d for d in x["device_trackers"] if d != eid]})
                    except (KeyError, IndexError, TypeError):
                        pass
                    ent.async_remove(eid)
                self.data["lich_su"] = [x for x in self.data["lich_su"] if x["k"] != k]
                self.save()
            return {"chia_se": False, "da_xoa": True}
        if su_kien == "tat":
            if p:
                p["chia_se"] = False
                self._huy_cho(k)
                self.save()
                async_dispatcher_send(self.hass, SIGNAL_DOI, k)
            return {"chia_se": False}
        moi = p is None
        if moi:
            p = self.data["nguoi"][k] = {"ten": (nguoi or (user.name if user else "") or "Thành viên")[:60], "user_id": user.id if user else None,
                                         "trang_thai": None, "luc": None}
        p.update({"chia_se": True, "thiet_bi": (thiet_bi or "")[:60], "bao_luc": time.time()})
        if moi:
            async_dispatcher_send(self.hass, SIGNAL_MOI, k)
        if su_kien == "vao":
            self._huy_cho(k)
            self._doi(k, "home")
        elif su_kien == "ra":
            if p.get("trang_thai") != "not_home" and k not in self._cho:
                # @callback: chạy trong vòng sự kiện (lambda thường bị đẩy sang luồng phụ → không cập nhật được thực thể)
                self._cho[k] = async_call_later(self.hass, CHO_RA, callback(lambda _now, k=k: self._het_cho(k)))
        self.save()
        return {"chia_se": True, "trang_thai": p.get("trang_thai"), "cho_ra": k in self._cho}

    def _huy_cho(self, k):
        if (c := self._cho.pop(k, None)):
            c()

    @callback
    def _het_cho(self, k):
        self._cho.pop(k, None)
        self._doi(k, "not_home")
        self.save()

    @callback
    def _doi(self, k, st):
        p = self.data["nguoi"][k]
        if p.get("trang_thai") == st:
            return
        p["trang_thai"], p["luc"] = st, time.time()
        self.data["lich_su"].append({"k": k, "st": st, "luc": p["luc"]})
        _LOGGER.info("Ai ở nhà: %s → %s", p["ten"], st)
        async_dispatcher_send(self.hass, SIGNAL_DOI, k)

    async def gan_person(self, k: str, entity_id: str):
        """Gắn thực thể vào person TRÙNG TÊN (ưu tiên person của chính tài khoản HA); không có thì tạo person mới.
        Không gắn theo tài khoản khi tên khác: nhiều nhà cả gia đình dùng chung một tài khoản HA (thử 104: gắn nhầm person.hatismart)."""
        p = self.data["nguoi"][k]
        try:
            coll = self.hass.data["person"][1]
        except (KeyError, IndexError, TypeError):
            _LOGGER.warning("Ai ở nhà: không thấy tích hợp person")
            return
        items = list(coll.async_items())
        if any(entity_id in (x.get("device_trackers") or []) for x in items):
            return
        norm = lambda s: "".join(ch for ch in (s or "").lower() if ch.isalnum())
        hit = next((x for x in items if p.get("user_id") and x.get("user_id") == p["user_id"] and norm(x.get("name")) == norm(p["ten"])), None) \
            or next((x for x in items if norm(x.get("name")) == norm(p["ten"])), None)
        if hit:
            await coll.async_update_item(hit["id"], {"device_trackers": [*(hit.get("device_trackers") or []), entity_id]})
            _LOGGER.info("Ai ở nhà: gắn %s vào person %s", entity_id, hit.get("name"))
        else:
            co_tk = p.get("user_id") and not any(x.get("user_id") == p["user_id"] for x in items)
            await coll.async_create_item({"name": p["ten"], "user_id": p["user_id"] if co_tk else None, "device_trackers": [entity_id]})
            _LOGGER.info("Ai ở nhà: tạo person %s", p["ten"])


def _vt(hass) -> ViTri | None:
    return hass.data.get(f"{DOMAIN}_vi_tri")


class ViTriView(HomeAssistantView):
    url = "/api/hatismart/vi-tri"
    name = "api:hatismart:vi_tri"

    async def get(self, request):
        hass, user = request.app["hass"], request.get("hass_user")
        vt = _vt(hass)
        if not vt:
            return self.json({"bat": False})
        z = hass.states.get("zone.home")
        nha = {"lat": hass.config.latitude, "lon": hass.config.longitude,
               "ban_kinh": float((z.attributes.get("radius") if z else None) or 100)}
        k = khoa(user, request.query.get("nguoi"))
        ent = er.async_get(hass)
        tv = []
        for kk, p in vt.data["nguoi"].items():
            if not p.get("chia_se"):
                continue
            tv.append({"ten": p["ten"], "o_nha": p.get("trang_thai") == "home" if p.get("trang_thai") else None, "tu_luc": p.get("luc"),
                       "cua_toi": kk == k, "entity_id": ent.async_get_entity_id("device_tracker", DOMAIN, f"vi_tri_{kk}")})
        me = vt.nguoi(k) or {}
        return self.json({"bat": bool(vt.data.get("bat")), "nha": nha, "thanh_vien": tv,
                          "toi": {"chia_se": bool(me.get("chia_se")), "trang_thai": me.get("trang_thai")}})

    async def post(self, request):
        hass, user = request.app["hass"], request.get("hass_user")
        vt = _vt(hass)
        if not vt:
            return self.json({"error": "chưa sẵn sàng"}, status_code=503)
        try:
            body = await request.json()
        except ValueError:
            return self.json({"error": "bad_request"}, status_code=400)
        if "bat" in body:
            if not (user and user.is_admin):
                return self.json({"error": "chỉ quản trị"}, status_code=403)
            vt.data["bat"] = bool(body["bat"])
            vt.save()
            _LOGGER.info("Ai ở nhà: %s bởi %s", "bật" if vt.data["bat"] else "tắt", user.name)
            return self.json({"bat": vt.data["bat"]})
        if not vt.data.get("bat"):
            return self.json({"bat": False})
        sk = body.get("su_kien")
        if sk not in ("vao", "ra", "tat", "xoa"):
            return self.json({"error": "su_kien phải là vao / ra / tat"}, status_code=400)
        return self.json({"bat": True, **await vt.bao(user, str(body.get("nguoi") or ""), sk, str(body.get("thiet_bi") or ""))})


VIEWS = [ViTriView]


async def async_setup(hass: HomeAssistant) -> ViTri:
    vt = _vt(hass)
    if vt is None:
        vt = ViTri(hass)
        await vt.load()
        hass.data[f"{DOMAIN}_vi_tri"] = vt
    return vt
