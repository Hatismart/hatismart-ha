"""Gói kỹ năng quản gia tải từ văn phòng Hatismart (1.31) — đổi lời dặn, công cụ, cách làm của AI mà KHÔNG cần cập nhật app
hay cầu.

Gói là DỮ LIỆU, không phải mã: lời dặn (system) + danh sách công cụ. Mỗi công cụ ghi rõ ai chạy:
  "chay": "app"  → app Hatismart Pro chạy (tên phải là công cụ app đã biết — APP_TOOLS), cầu trả về app như trước
  "chay": "cau"  → cầu chạy bằng một THAO TÁC GỐC có sẵn trong cầu (THAO_TAC), "co_dinh" là tham số cố định ghép thêm
  "loi_dan" (tuỳ chọn) → lời dặn riêng của công cụ, chỉ đưa vào khi công cụ đang dùng được (vd tim_nhac khi nhà có Spotify)
Kỹ năng mới = công cụ mới ghép từ thao tác gốc + lời dặn → chỉ cần phát hành gói mới ở văn phòng. Thao tác gốc mới mới cần
cập nhật cầu. Văn phòng hay đường mạng có bị chiếm thì gói cũng không thể chạy lệnh tuỳ ý trên máy nhà: chỉ chọn được
trong các thao tác gốc, và mọi lệnh điều khiển vẫn đi qua app (kiểm quyền người dùng, hỏi lại việc nhạy cảm).

Bản phát hành: {"goi": {...}, "chu_ky": "<base64 Ed25519 trên JSON chuẩn của goi>"}; khoá công khai nằm trong cầu (KHOA_CONG_KHAI),
khoá riêng chỉ ở máy văn phòng (.80, ~/.hatismart-ky-nang/ky-nang-ed25519.pem — ngoài thư mục gắn vào container). Sai chữ ký / sai cấu trúc → bỏ, giữ gói đang dùng.

Lấy gói: ai.json "ky_nang_url" (vd http://192.168.88.80:8791/ky-nang) + "kenh" ("on_dinh" mặc định, "thu" cho máy thử)
→ GET <url>/<kenh>.json mỗi 30 phút (và khi quản trị bấm tải lại). Lưu <cấu hình HA>/hatismart/ky_nang.json, bản trước ở
ky_nang.cu.json. Chưa có gói hợp lệ → dùng lời dặn + công cụ đóng sẵn trong cầu (ai_prompt.json), như các bản trước.

GET  /api/hatismart/ai/ky-nang  (mọi người dùng) → {phien_ban, kenh, nguon, luc_tai, loi, cong_cu: [{ten, chay}],
                                   ky_nang: [{ma, ten, bieu_tuong, mo_ta, goi_y, cong_cu}]}  (nút kỹ năng trong app)
POST /api/hatismart/ai/ky-nang  (quản trị) {"tai_lai": true} | {"khoi_phuc": true} (đổi qua lại gói hiện tại ↔ gói trước)
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from datetime import timedelta

from aiohttp import ClientTimeout

from homeassistant.components.http import HomeAssistantView
from homeassistant.helpers.event import async_track_time_interval

from .const import VERSION

_LOGGER = logging.getLogger(__name__)

KHOA_CONG_KHAI = "LIx/876rA8dhMY/JD3h7dJHl3hGDbYWPxX6+F7WRI6w="
CHU_KY = "hatismart_ky_nang"

# Công cụ app Hatismart Pro biết chạy (ProAssistant.swift — ProAIRunner). Thêm công cụ app mới phải cập nhật app → thêm vào đây.
APP_TOOLS = {"get_states", "control", "get_energy", "hen_gio", "tim_thiet_bi", "ke_hoach", "lich_lap", "tu_dong_hoa",
             "noi_qua_loa", "who_is_home", "tim_nhac"}
# Thao tác gốc cầu chạy được (thao_tac.py, ai_cong_cu.py, nhac.py)
THAO_TAC = {"get_states", "tim_thiet_bi", "tim_nhac", "lich_su", "ghi_nho", "doc_ghi_nho", "quen_ghi_nho"}

_TEN_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
_KENH_RE = re.compile(r"^[a-z0-9_]{1,20}$")
MAX_GOI = 400 * 1024
CHU_KY_30P = timedelta(minutes=30)


def _cfg_dir(hass) -> str:
    return hass.config.path("hatismart")


def _canon(goi: dict) -> bytes:
    return json.dumps(goi, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _ver(s: str) -> tuple:
    try:
        return tuple(int(x) for x in str(s).split("."))
    except ValueError:
        return (0,)


def kiem(ban: dict) -> tuple[dict | None, str | None]:
    """Kiểm bản phát hành → (gói đã chuẩn hoá, None) hoặc (None, lý do)."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    if not isinstance(ban, dict) or not isinstance(ban.get("goi"), dict) or not isinstance(ban.get("chu_ky"), str):
        return None, "sai cấu trúc"
    goi = ban["goi"]
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(KHOA_CONG_KHAI)).verify(base64.b64decode(ban["chu_ky"]), _canon(goi))
    except (InvalidSignature, ValueError):
        return None, "sai chữ ký"
    if goi.get("ten") != "hatismart-quan-gia":
        return None, "không phải gói quản gia"
    if _ver(goi.get("cau_toi_thieu", "0")) > _ver(VERSION):
        return None, f"cần cầu ≥ {goi.get('cau_toi_thieu')}"
    system = goi.get("system")
    if not isinstance(system, str) or not 200 <= len(system) <= 60000:
        return None, "lời dặn không hợp lệ"
    tools, seen = [], set()
    for t in goi.get("cong_cu") or []:
        if not isinstance(t, dict):
            return None, "công cụ sai dạng"
        ten, chay = t.get("name"), t.get("chay")
        if not isinstance(ten, str) or not _TEN_RE.match(ten) or ten in seen:
            return None, f"tên công cụ sai/trùng: {ten}"
        if not isinstance(t.get("description"), str) or len(t["description"]) > 6000:
            return None, f"mô tả {ten} không hợp lệ"
        sch = t.get("input_schema")
        if not isinstance(sch, dict) or sch.get("type") != "object":
            return None, f"input_schema {ten} không hợp lệ"
        if chay == "app":
            if ten not in APP_TOOLS:
                return None, f"app không biết công cụ {ten}"
        elif chay == "cau":
            if t.get("thao_tac", ten) not in THAO_TAC:
                return None, f"cầu không có thao tác {t.get('thao_tac', ten)}"
            if not isinstance(t.get("co_dinh", {}), dict):
                return None, f"co_dinh {ten} không hợp lệ"
        else:
            return None, f"công cụ {ten} thiếu chay app/cau"
        loi_dan = t.get("loi_dan")
        if loi_dan is not None and (not isinstance(loi_dan, str) or len(loi_dan) > 4000):
            return None, f"loi_dan {ten} không hợp lệ"
        seen.add(ten)
        tools.append({"name": ten, "description": t["description"], "input_schema": sch, "chay": chay,
                      "thao_tac": t.get("thao_tac", ten) if chay == "cau" else None, "co_dinh": t.get("co_dinh") or {},
                      "loi_dan": loi_dan})
    if not tools:
        return None, "gói không có công cụ"
    ghi_chu = [str(x)[:4000] for x in (goi.get("ghi_chu") or []) if isinstance(x, str)][:10]
    # danh sách kỹ năng để app hiện nút gợi ý (chỉ chữ, không ảnh hưởng cách chạy)
    meta = []
    for k in (goi.get("ky_nang") or [])[:40]:
        if isinstance(k, dict) and isinstance(k.get("ten"), str):
            meta.append({"ma": str(k.get("ma", ""))[:31], "ten": k["ten"][:60], "bieu_tuong": str(k.get("bieu_tuong", ""))[:8],
                         "mo_ta": str(k.get("mo_ta", ""))[:300],
                         "goi_y": [str(x)[:120] for x in (k.get("goi_y") or []) if isinstance(x, str)][:8],
                         "cong_cu": [str(x) for x in (k.get("cong_cu") or []) if str(x) in seen]})
    return {"phien_ban": str(goi.get("phien_ban", "?"))[:40], "kenh": str(goi.get("kenh", ""))[:20], "system": system,
            "ghi_chu": ghi_chu, "cong_cu": tools, "ky_nang": meta}, None


class KyNang:
    """Gói kỹ năng đang dùng của nhà này (một bản trong hass.data)."""

    def __init__(self, hass) -> None:
        self.hass = hass
        self.goi: dict | None = None
        self.luc_tai: float = 0
        self.loi: str | None = None
        self._huy = None

    @property
    def _path(self) -> str:
        return os.path.join(_cfg_dir(self.hass), "ky_nang.json")

    def _doc_file(self, path: str) -> dict | None:
        try:
            with open(path, encoding="utf-8") as f:
                goi, loi = kiem(json.load(f))
        except FileNotFoundError:
            return None
        except Exception as e:  # noqa: BLE001
            loi, goi = f"đọc lỗi: {e}", None
        if loi:
            _LOGGER.warning("Gói kỹ năng %s bỏ qua: %s", path, loi)
        return goi

    def _ghi(self, ban: dict) -> None:
        os.makedirs(_cfg_dir(self.hass), exist_ok=True)
        if os.path.exists(self._path):
            os.replace(self._path, self._path.replace(".json", ".cu.json"))
        tmp = self._path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(ban, f, ensure_ascii=False)
        os.replace(tmp, self._path)

    async def bat_dau(self) -> None:
        self.goi = await self.hass.async_add_executor_job(self._doc_file, self._path)
        self._huy = async_track_time_interval(self.hass, self._dinh_ky, CHU_KY_30P)
        self.hass.async_create_task(self.tai())

    def dung(self) -> None:
        if self._huy:
            self._huy()
            self._huy = None

    async def _dinh_ky(self, _now) -> None:
        await self.tai()

    async def tai(self) -> str:
        """Tải gói mới từ văn phòng. Trả về kết quả ngắn (để quản trị xem)."""
        from . import ai
        cfg = await self.hass.async_add_executor_job(ai._load_cfg, self.hass.config.path("hatismart", "ai.json"))
        url = ((cfg or {}).get("ky_nang_url") or "").rstrip("/")
        kenh = (cfg or {}).get("kenh") or "on_dinh"
        if not url:
            self.loi = None
            return "chưa đặt ky_nang_url"
        if not url.startswith(("http://", "https://")) or not _KENH_RE.match(kenh):
            self.loi = "ky_nang_url / kenh không hợp lệ"
            return self.loi
        from homeassistant.helpers.aiohttp_client import async_get_clientsession
        try:
            async with async_get_clientsession(self.hass).get(f"{url}/{kenh}.json", timeout=ClientTimeout(total=20)) as r:
                if r.status != 200:
                    self.loi = f"văn phòng trả {r.status}"
                    return self._bao()
                if (r.content_length or 0) > MAX_GOI:
                    self.loi = "gói quá lớn"
                    return self._bao()
                raw = b""
                async for chunk in r.content.iter_chunked(64 * 1024):
                    raw += chunk
                    if len(raw) > MAX_GOI:
                        break
        except Exception as e:  # noqa: BLE001
            self.loi = f"không tải được: {str(e)[:120]}"
            return self._bao()
        if len(raw) > MAX_GOI:
            self.loi = "gói quá lớn"
            return self._bao()
        try:
            ban = json.loads(raw)
        except ValueError:
            self.loi = "gói không phải JSON"
            return self._bao()
        goi, loi = kiem(ban)
        self.luc_tai = time.time()
        if loi:
            self.loi = loi
            _LOGGER.warning("Gói kỹ năng từ %s bị bỏ: %s", url, loi)
            return loi
        self.loi = None
        if self.goi and self.goi["phien_ban"] == goi["phien_ban"]:
            return f"đang dùng {goi['phien_ban']}"
        await self.hass.async_add_executor_job(self._ghi, ban)
        self.goi = goi
        _LOGGER.info("Đã nhận gói kỹ năng %s (kênh %s)", goi["phien_ban"], goi["kenh"])
        return f"đã cập nhật {goi['phien_ban']}"

    def _bao(self) -> str:
        self.luc_tai = time.time()
        _LOGGER.warning("Gói kỹ năng: %s", self.loi)
        return self.loi

    async def khoi_phuc(self) -> str:
        cu = self._path.replace(".json", ".cu.json")

        def doi() -> bool:
            if not os.path.exists(cu):
                return False
            tmp = self._path + ".doi"
            if os.path.exists(self._path):
                os.replace(self._path, tmp)
            os.replace(cu, self._path)
            if os.path.exists(tmp):
                os.replace(tmp, cu)
            return True

        if not await self.hass.async_add_executor_job(doi):
            return "không có gói trước"
        self.goi = await self.hass.async_add_executor_job(self._doc_file, self._path)
        return f"đang dùng {self.goi['phien_ban'] if self.goi else 'gói đóng sẵn'}"

    def trang_thai(self) -> dict:
        g = self.goi
        return {"phien_ban": g["phien_ban"] if g else None, "kenh": g["kenh"] if g else None,
                "nguon": "van_phong" if g else "dong_san", "luc_tai": int(self.luc_tai) or None, "loi": self.loi,
                "cong_cu": [{"ten": t["name"], "chay": t["chay"]} for t in (g["cong_cu"] if g else [])],
                "ky_nang": (g or {}).get("ky_nang") or []}


def get(hass) -> KyNang | None:
    return hass.data.get(CHU_KY)


async def async_setup(hass) -> None:
    if get(hass) is None:
        kn = KyNang(hass)
        hass.data[CHU_KY] = kn
        await kn.bat_dau()


def async_unload(hass) -> None:
    kn = hass.data.pop(CHU_KY, None)
    if kn:
        kn.dung()


class KyNangView(HomeAssistantView):
    url = "/api/hatismart/ai/ky-nang"
    name = "api:hatismart:ai_ky_nang"

    async def get(self, request):
        kn = get(request.app["hass"])
        return self.json(kn.trang_thai() if kn else {"nguon": "dong_san"})

    async def post(self, request):
        user = request.get("hass_user")
        if not user or not user.is_admin:
            return self.json({"error": "admin_only"}, status_code=403)
        kn = get(request.app["hass"])
        if kn is None:
            return self.json({"error": "not_loaded"}, status_code=503)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        kq = await (kn.khoi_phuc() if body.get("khoi_phuc") else kn.tai())
        return self.json({"ket_qua": kq, **kn.trang_thai()})


VIEWS = [KyNangView]
