"""Đọc / ghi file cấu hình YAML của Home Assistant cho Hatismart Ops (kỹ thuật sửa knx_*.yaml, packages… từ xa).

Chỉ tài khoản quản trị. Chỉ trong thư mục cấu hình (/config), không theo liên kết ra ngoài.
- Đọc: .yaml .yml .json .txt .conf .log (trừ file bí mật).
- Ghi: chỉ .yaml / .yml. Trước khi ghi luôn chép bản cũ vào <config>/hatismart/sao_luu_tep/; có kiểm tra
  "bản đang có trên đĩa đúng là bản đã đọc" (sha256) để hai người không ghi đè nhau.
- Cấm hẳn: secrets.yaml, .storage/, thư mục ẩn, cơ sở dữ liệu, khoá/chứng chỉ, file khoá AI của cầu.
"""
from __future__ import annotations

import hashlib
import logging
import os
import time
from pathlib import Path

from aiohttp import web

from homeassistant.components.http import HomeAssistantView

_LOGGER = logging.getLogger(__name__)

READ_EXT = {".yaml", ".yml", ".json", ".txt", ".conf", ".log"}
WRITE_EXT = {".yaml", ".yml"}
DENY_NAMES = {"secrets.yaml", "ai.json", "known_devices.yaml"}
DENY_PARTS = {".storage", ".cloud", ".ssh", "deps", "tts", "__pycache__", "sao_luu_tep"}
DENY_SUFFIX = (".db", ".db-wal", ".db-shm", ".key", ".pem", ".crt", ".p12", ".pfx", ".sqlite")
MAX_READ = 2 * 1024 * 1024
MAX_WRITE = 1024 * 1024
BACKUP_DIR = "hatismart/sao_luu_tep"


def _admin(request) -> bool:
    u = request.get("hass_user")
    return bool(u and u.is_admin)


def _root(request) -> Path:
    return Path(request.app["hass"].config.config_dir).resolve()


def _resolve(request, rel: str, write: bool = False, folder: bool = False) -> Path:
    """Đường dẫn tương đối trong /config → Path đã kiểm. Sai luật thì ValueError (thông báo tiếng Việt)."""
    rel = (rel or "").strip().lstrip("/")
    root = _root(request)
    p = (root / rel).resolve()
    if p != root and root not in p.parents:
        raise ValueError("chỉ được trong thư mục cấu hình HA")
    parts = p.relative_to(root).parts
    if any(x in DENY_PARTS or (x.startswith(".") and x not in (".",)) for x in parts):
        raise ValueError("thư mục này không được phép (.storage, thư mục ẩn, sao lưu…)")
    if folder:
        return p
    if p.name in DENY_NAMES or p.name.endswith(DENY_SUFFIX):
        raise ValueError(f"không được {'ghi' if write else 'đọc'} file {p.name} (bí mật / dữ liệu)")
    ext = p.suffix.lower()
    if ext not in (WRITE_EXT if write else READ_EXT):
        raise ValueError("chỉ " + ("ghi file .yaml/.yml" if write else "đọc file " + " ".join(sorted(READ_EXT))))
    return p


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class FilesView(HomeAssistantView):
    """GET ?thu_muc=<đường dẫn> → danh sách file/thư mục được phép."""
    url = "/api/hatismart/tep/ds"
    name = "api:hatismart:tep:ds"

    async def get(self, request):
        if not _admin(request):
            return web.json_response({"error": "chỉ quản trị"}, status=403)
        try:
            d = _resolve(request, request.query.get("thu_muc", ""), folder=True)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        root = _root(request)

        def ls():
            if not d.is_dir():
                raise FileNotFoundError
            out = []
            for x in sorted(d.iterdir(), key=lambda y: (not y.is_dir(), y.name.lower())):
                if x.name.startswith(".") or x.name in DENY_PARTS or x.name in DENY_NAMES or x.name.endswith(DENY_SUFFIX):
                    continue
                if x.is_file() and x.suffix.lower() not in READ_EXT:
                    continue
                st = x.stat()
                out.append({"ten": x.name, "duong_dan": str(x.relative_to(root)), "thu_muc": x.is_dir(),
                            "kich_thuoc": st.st_size if x.is_file() else None, "sua_luc": int(st.st_mtime)})
            return out
        try:
            items = await request.app["hass"].async_add_executor_job(ls)
        except FileNotFoundError:
            return web.json_response({"error": "không có thư mục này"}, status=404)
        return web.json_response({"thu_muc": str(d.relative_to(root)) if d != root else "", "muc": items[:500]})


class FileView(HomeAssistantView):
    """GET ?duong_dan= → nội dung + sha; POST {duong_dan, noi_dung, sha_cu} → ghi (sao lưu trước)."""
    url = "/api/hatismart/tep"
    name = "api:hatismart:tep"

    async def get(self, request):
        if not _admin(request):
            return web.json_response({"error": "chỉ quản trị"}, status=403)
        try:
            p = _resolve(request, request.query.get("duong_dan", ""))
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)

        def rd():
            if not p.is_file():
                raise FileNotFoundError
            if p.stat().st_size > MAX_READ:
                raise OverflowError
            return p.read_bytes()
        try:
            b = await request.app["hass"].async_add_executor_job(rd)
        except FileNotFoundError:
            return web.json_response({"error": "không có file này", "co": False}, status=404)
        except OverflowError:
            return web.json_response({"error": "file lớn quá 2 MB"}, status=413)
        return web.json_response({"duong_dan": str(p.relative_to(_root(request))), "noi_dung": b.decode("utf-8", "replace"),
                                  "sha": _sha(b), "kich_thuoc": len(b)})

    async def post(self, request):
        if not _admin(request):
            return web.json_response({"error": "chỉ quản trị"}, status=403)
        try:
            body = await request.json()
            p = _resolve(request, str(body.get("duong_dan", "")), write=True)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        new = str(body.get("noi_dung", "")).encode("utf-8")
        if len(new) > MAX_WRITE:
            return web.json_response({"error": "nội dung lớn quá 1 MB"}, status=413)
        expect = body.get("sha_cu")                    # None = file mới (phải chưa tồn tại); "" = bỏ qua kiểm tra (không khuyến khích)
        root = _root(request)
        user = (request.get("hass_user").name if request.get("hass_user") else "?")

        def wr():
            old = p.read_bytes() if p.is_file() else None
            if expect is None and old is not None:
                return 409, {"error": "file đã có — đọc file trước rồi gửi sha_cu"}
            if expect and old is not None and _sha(old) != expect:
                return 409, {"error": "file đã bị sửa sau lần đọc (sha khác) — đọc lại rồi sửa", "sha_hien_tai": _sha(old)}
            bk = None
            if old is not None:
                bdir = root / BACKUP_DIR
                bdir.mkdir(parents=True, exist_ok=True)
                bk = bdir / (str(p.relative_to(root)).replace("/", "__") + "." + time.strftime("%Y%m%d-%H%M%S"))
                bk.write_bytes(old)
                # giữ 30 bản mới nhất cho mỗi file
                same = sorted(bdir.glob(bk.name.rsplit(".", 1)[0] + ".*"))
                for x in same[:-30]:
                    x.unlink(missing_ok=True)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".hatismart-tmp")
            tmp.write_bytes(new)
            os.replace(tmp, p)
            return 200, {"duong_dan": str(p.relative_to(root)), "sha": _sha(new), "sha_cu": _sha(old) if old is not None else None,
                         "sao_luu": str(bk.relative_to(root)) if bk else None, "tao_moi": old is None}
        code, res = await request.app["hass"].async_add_executor_job(wr)
        if code == 200:
            _LOGGER.warning("Hatismart: %s ghi file %s (sao lưu %s)", user, res["duong_dan"], res["sao_luu"])
        return web.json_response(res, status=code)


VIEWS = [FilesView, FileView]
