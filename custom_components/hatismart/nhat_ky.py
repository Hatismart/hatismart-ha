"""Nhật ký quản gia trên MÁY CHỦ NHÀ (1.29) — bật theo nhà: ai.json "nhat_ky": true (mặc định tắt).

Mỗi người một sổ: khoá = tài khoản HA + tên thành viên trong app (nhiều nhà dùng chung một tài khoản HA cho cả gia đình).
Thư mục /config/hatismart/nhat_ky/<khoá>/YYYY-MM.jsonl (quyền 600), tự xoá tháng cũ hơn 3 tháng.
Hai loại dòng:
  "tin": tin hiển thị trong app (app gửi sau mỗi lượt) → xem lại lịch sử trên mọi điện thoại của người đó
  "phan_hoi": người dùng bấm 👍 / 👎 / Hoàn tác trên một câu trả lời (1.29.1) — tín hiệu chính để tìm ca AI làm sai
  "ai":  nhật ký kỹ thuật mỗi lần gọi AI (câu hỏi, công cụ cầu tự chạy, lệnh trả app, lỗi, thời gian, token) → văn phòng phân tích
Không ghi khoá API, không ghi danh sách thiết bị / trạng thái nhà.

API (đăng nhập HA):
  GET    /api/hatismart/ai/lich-su?nguoi=…&limit=80   tin của chính mình  → {"bat": bool, "tin": [...]}
  POST   /api/hatismart/ai/lich-su {"nguoi", "tin": [...]} thêm tin
  DELETE /api/hatismart/ai/lich-su?nguoi=…             xoá TOÀN BỘ sổ của mình (cả nhật ký kỹ thuật)
  GET    /api/hatismart/ai/nhat-ky?thang=YYYY-MM        chỉ quản trị: mọi sổ của tháng (văn phòng lấy về phân tích)
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import time
from datetime import datetime

from homeassistant.components.http import HomeAssistantView

_LOGGER = logging.getLogger(__name__)
GIU_THANG = 3
_MAX_TIN = 40            # mỗi lần app gửi tối đa
_da_don: dict[str, str] = {}


def _root(hass) -> str:
    return hass.config.path("hatismart", "nhat_ky")


def khoa(user, nguoi: str | None) -> str:
    uid = user.id if user else "?"
    n = (nguoi or "").strip().lower()[:60]
    return hashlib.sha1(f"{uid}|{n}".encode()).hexdigest()[:16]


def _ghi_sync(root: str, k: str, rows: list[dict], meta: dict) -> None:
    d = os.path.join(root, k)
    os.makedirs(d, mode=0o700, exist_ok=True)
    mp = os.path.join(d, "nguoi.json")
    if not os.path.exists(mp):
        fd = os.open(mp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
    p = os.path.join(d, datetime.now().strftime("%Y-%m") + ".jsonl")
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    # dọn tháng cũ, mỗi sổ một lần mỗi ngày
    today = datetime.now().strftime("%Y-%m-%d")
    if _da_don.get(k) != today:
        _da_don[k] = today
        now = datetime.now()
        han = f"{now.year - (1 if now.month <= GIU_THANG else 0):04d}-{(now.month - GIU_THANG - 1) % 12 + 1:02d}"
        for fn in os.listdir(d):
            if fn.endswith(".jsonl") and fn[:7] < han:
                os.remove(os.path.join(d, fn))


async def ghi(hass, user, nguoi: str | None, rows: list[dict]) -> None:
    meta = {"ha_user": user.name if user else "?", "quan_tri": bool(user and user.is_admin), "nguoi": (nguoi or "")[:60]}
    try:
        await hass.async_add_executor_job(_ghi_sync, _root(hass), khoa(user, nguoi), rows, meta)
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("Ghi nhật ký quản gia lỗi: %s", e)


def _doc_sync(d: str, months: list[str] | None = None) -> list[dict]:
    out: list[dict] = []
    if not os.path.isdir(d):
        return out
    for fn in sorted(os.listdir(d)):
        if not fn.endswith(".jsonl") or (months and fn[:7] not in months):
            continue
        with open(os.path.join(d, fn), encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


async def bat(hass) -> bool:
    from .ai import _load_cfg   # tránh vòng import
    cfg = await hass.async_add_executor_job(_load_cfg, hass.config.path("hatismart", "ai.json"))
    return bool(cfg and cfg.get("nhat_ky"))


def _tin(t: dict) -> dict | None:
    if not isinstance(t, dict) or not t.get("id") or t.get("kind") not in ("user", "assistant", "error"):
        return None
    acts = [str(a)[:120] for a in (t.get("actions") or [])[:12]] if isinstance(t.get("actions"), list) else []
    return {"loai": "tin", "id": str(t["id"])[:40], "kind": t["kind"], "text": str(t.get("text") or "")[:4000],
            "actions": acts, "date": float(t.get("date") or time.time())}


class LichSuView(HomeAssistantView):
    url = "/api/hatismart/ai/lich-su"
    name = "api:hatismart:ai:lich_su"

    async def get(self, request):
        hass, user = request.app["hass"], request.get("hass_user")
        if not await bat(hass):
            return self.json({"bat": False, "tin": []})
        try:
            limit = max(1, min(200, int(request.query.get("limit", "80"))))
        except ValueError:
            limit = 80
        d = os.path.join(_root(hass), khoa(user, request.query.get("nguoi")))
        now = datetime.now()
        months = [f"{now.year - (1 if now.month <= i else 0):04d}-{(now.month - i - 1) % 12 + 1:02d}" for i in range(GIU_THANG + 1)]
        rows = await hass.async_add_executor_job(_doc_sync, d, months)
        seen, tin = set(), []
        for r in rows:
            if r.get("loai") == "tin" and r.get("id") not in seen:
                seen.add(r["id"])
                tin.append({k: r[k] for k in ("id", "kind", "text", "actions", "date") if k in r})
        tin.sort(key=lambda x: x.get("date", 0))
        return self.json({"bat": True, "tin": tin[-limit:]})

    async def post(self, request):
        hass, user = request.app["hass"], request.get("hass_user")
        if not await bat(hass):
            return self.json({"bat": False})
        try:
            body = await request.json()
        except ValueError:
            return self.json({"error": "bad_request"}, status_code=400)
        rows = [x for x in (_tin(t) for t in (body.get("tin") or [])[:_MAX_TIN]) if x]
        for f in (body.get("phan_hoi") or [])[:_MAX_TIN]:
            if isinstance(f, dict) and f.get("tin_id") and f.get("gia_tri") in ("tot", "chua_tot", "hoan_tac", "bo"):
                rows.append({"loai": "phan_hoi", "tin_id": str(f["tin_id"])[:40], "gia_tri": f["gia_tri"],
                             "ghi_chu": str(f.get("ghi_chu") or "")[:300], "luc": time.time()})
        if rows:
            await ghi(hass, user, body.get("nguoi"), rows)
        return self.json({"bat": True, "da_ghi": len(rows)})

    async def delete(self, request):
        hass, user = request.app["hass"], request.get("hass_user")
        d = os.path.join(_root(hass), khoa(user, request.query.get("nguoi")))
        await hass.async_add_executor_job(lambda: shutil.rmtree(d, ignore_errors=True))
        _LOGGER.info("Quản gia: %s xoá sổ nhật ký của mình", user.name if user else "?")
        return self.json({"da_xoa": True})


class NhatKyView(HomeAssistantView):
    """Quản trị / văn phòng lấy nhật ký một tháng để phân tích (không có tên thật: chỉ mã sổ, tên tài khoản HA, tên trong app)."""
    url = "/api/hatismart/ai/nhat-ky"
    name = "api:hatismart:ai:nhat_ky"

    async def get(self, request):
        hass, user = request.app["hass"], request.get("hass_user")
        if not (user and user.is_admin):
            return self.json({"error": "chỉ quản trị"}, status_code=403)
        thang = request.query.get("thang") or datetime.now().strftime("%Y-%m")

        def doc():
            root, out = _root(hass), []
            if not os.path.isdir(root):
                return out
            for k in sorted(os.listdir(root)):
                meta = {}
                try:
                    with open(os.path.join(root, k, "nguoi.json"), encoding="utf-8") as f:
                        meta = json.load(f)
                except (OSError, ValueError):
                    pass
                rows = _doc_sync(os.path.join(root, k), [thang])
                if rows:
                    out.append({"so": k, **meta, "dong": rows})
            return out

        return self.json({"thang": thang, "so": await hass.async_add_executor_job(doc)})


VIEWS = [LichSuView, NhatKyView]
