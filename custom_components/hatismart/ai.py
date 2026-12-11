"""Trợ lý AI chạy ngay trong cầu Hatismart (giai đoạn thử, 11/2026).

App Hatismart Pro gửi câu hỏi + danh sách thiết bị người dùng được phép dùng → cầu gọi mô hình AI (cổng kiểu Anthropic
Messages: vilao.ai / OpenRouter / Anthropic) → trả về câu trả lời và các lệnh công cụ. App tự thực hiện lệnh qua HA với
quyền của chính người dùng rồi gửi kết quả về (vòng lặp nằm ở app, giống hàm đám mây aiChat).

POST /api/hatismart/ai/chat   (xác thực HA của app)
  Body: {context, history: "<chuỗi JSON>"|"", text? | toolResults?: [{tool_use_id, content, is_error?}], now?, final?}
  final (kèm toolResults): app đã tự viết câu xác nhận → cầu chỉ ghi vào lịch sử, không gọi AI (nhanh gấp đôi, 1.13.1)
  Trả về: {history: "<chuỗi JSON>", reply, toolCalls: [{id, name, input}], usage, costUSD, model, ms, remaining}
  1.25: thêm "cau_chay": ["get_states", "tim_thiet_bi"] + "vai": "day_du"|"thanh_vien" → cầu tự chạy công cụ chỉ-đọc đó và
  hỏi tiếp AI (tối đa 3 lần), trả thêm cau_da_chay (số lệnh đã chạy) + them_thiet_bi [{entity_id, name}] (xem ai_cong_cu.py)
  1.26: ai.json có "trang_thai_san": true (bật theo từng nhà, mặc định tắt) + app gửi cau_chay có get_states → cầu điền trạng
  thái đọc ngay trong HA vào cột trạng thái của <thiet_bi> và báo AI trả lời luôn → câu hỏi trạng thái chỉ còn 1 lần gọi AI.
  1.27: ai.json "nhac": true + app gửi cau_chay có "tim_nhac" + nhà có Spotify → AI có thêm công cụ tim_nhac (nhac.py).
GET  /api/hatismart/ai/chat   → {enabled, model} (app kiểm tra có dùng được không)
GET/POST /api/hatismart/ai/cai-dat (quản trị, 1.23) → xem / đặt cổng AI: {"base_url", "key", "model"?, "daily_limit"?} hoặc {"xoa": true}
  1.26/1.27: {"trang_thai_san"?, "effort"?: "low"|"medium"|"high"|"", "nhac"?: true|false} (không kèm key) → chỉ đổi tuỳ chọn, giữ khoá và ai.json.cu
  1.25.1: mỗi lần đổi giữ bản trước ở ai.json.cu; {"khoi_phuc": true} đổi qua lại bản hiện tại ↔ bản cũ
  Nhà khách dùng CỔNG AI VĂN PHÒNG (.80): base_url = https://<tên miền cổng>/v1, key = mã nhà do cổng cấp (không phải khoá
  Anthropic). Khoá không bao giờ trả ra ngoài.

Cấu hình: file <thư mục cấu hình HA>/hatismart/ai.json (chỉ quản trị máy đọc được), ví dụ
  {"key": "sk-…", "base_url": "https://api.vilao.ai/v1", "model": "deepseek-v4.1-flash-req", "daily_limit": 200}
Chưa có file/khoá → 404 {"error": "ai_not_configured"} (app chuyển sang hàm đám mây).
Hướng dẫn cho AI + công cụ: ai_prompt.json, sinh từ app_hatismart_pro/ai-relay/functions/assistant.js (một nguồn duy nhất).
Lưu ý: khoá nằm trên máy HA của nhà → chỉ dùng cho showroom/thử; bán cho khách thật thì giữ khoá ở dịch vụ đám mây.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone

from aiohttp import ClientTimeout

from homeassistant.components.http import HomeAssistantView

from . import ai_cong_cu, ky_nang, nhac, nhat_ky, thao_tac

_LOGGER = logging.getLogger(__name__)

_PROMPT_PATH = os.path.join(os.path.dirname(__file__), "ai_prompt.json")
MAX_BODY = 400 * 1024
MAX_CONTEXT = 120 * 1024
MAX_TOKENS = 4000
_MAX_INNER = 4   # số lần cầu tự chạy công cụ (chỉ-đọc / ghi nhớ) rồi hỏi tiếp AI trong một yêu cầu; lần cuối cấm gọi công cụ
_VN = timezone(timedelta(hours=7))
_FRESH_NOTE = ("Cột trạng thái trong <thiet_bi> vừa được đọc trực tiếp từ máy chủ ngay lúc người dùng hỏi, không cũ. "
               "Câu hỏi về trạng thái của thiết bị có trong danh sách (đang bật gì, nhiệt độ, rèm, cửa…) thì trả lời luôn từ đó, "
               "không gọi get_states. Khi người dùng báo đi làm, ra ngoài, đi ngủ mà nhà không có cảnh phù hợp: xem luôn cột trạng thái rồi gọi control "
               "turn_off (hoi_truoc = true) cho thứ nên tắt, không gọi get_states. Thiết bị không có trong danh sách thì vẫn gọi tim_thiet_bi.")

_prompt: dict | None = None
_cfg_cache: tuple[float, dict | None] = (0.0, None)
_quota: dict[str, int] = {}   # "<user_id>_<ngày>" → số lượt (đếm trong bộ nhớ, khởi động lại thì đếm lại)


def _load_prompt() -> dict:
    global _prompt
    if _prompt is None:
        with open(_PROMPT_PATH, encoding="utf-8") as f:
            _prompt = json.load(f)
    return _prompt


def _load_cfg(path: str) -> dict | None:
    global _cfg_cache
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    if _cfg_cache[0] == mtime:
        return _cfg_cache[1]
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("Đọc %s lỗi: %s", path, e)
        cfg = None
    _cfg_cache = (mtime, cfg)
    return cfg


def _take_quota(user_id: str, limit: int) -> int | None:
    """Trừ 1 lượt; trả về số lượt còn lại, None nếu hết."""
    day = datetime.now(_VN).strftime("%Y-%m-%d")
    for k in [k for k in _quota if not k.endswith(day)]:
        _quota.pop(k, None)
    key = f"{user_id}_{day}"
    n = _quota.get(key, 0)
    if n >= limit:
        return None
    _quota[key] = n + 1
    return limit - n - 1


def _tool_results(results: list) -> list:
    out = []
    for r in results:
        c = r.get("content")
        block = {"type": "tool_result", "tool_use_id": str(r.get("tool_use_id")),
                 "content": c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)}
        if r.get("is_error"):
            block["is_error"] = True
        out.append(block)
    return out


def _persona(request, user) -> str:
    """Vai quản gia: hồ sơ lưu trong cầu (quản trị đặt trong app); chưa đặt thì dùng mặc định."""
    from . import _data, quan_gia
    d = _data(request)
    return quan_gia.loi_nhac((d.config.get("quan_gia") if d else None), user.name if user else "")


class AIChatView(HomeAssistantView):
    url = "/api/hatismart/ai/chat"
    name = "api:hatismart:ai_chat"

    async def get(self, request):
        hass = request.app["hass"]
        cfg = await hass.async_add_executor_job(_load_cfg, hass.config.path("hatismart", "ai.json"))
        return self.json({"enabled": bool(cfg and cfg.get("key")), "model": (cfg or {}).get("model", "")})

    async def post(self, request):
        hass = request.app["hass"]
        user = request.get("hass_user")
        cfg = await hass.async_add_executor_job(_load_cfg, hass.config.path("hatismart", "ai.json"))
        if not cfg or not cfg.get("key"):
            return self.json({"error": "ai_not_configured"}, status_code=404)
        if (request.content_length or 0) > MAX_BODY:
            return self.json({"error": "too_long"}, status_code=413)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return self.json({"error": "bad_request"}, status_code=400)

        context, text, results = body.get("context"), body.get("text"), body.get("toolResults")
        history = body.get("history") or []
        if isinstance(history, str):
            try:
                history = json.loads(history) if history else []
            except ValueError:
                return self.json({"error": "bad_history"}, status_code=400)
        if not isinstance(context, str) or len(context) > MAX_CONTEXT or not isinstance(history, list):
            return self.json({"error": "bad_request"}, status_code=400)
        has_text = isinstance(text, str) and text.strip()
        has_results = isinstance(results, list) and len(results) > 0
        if bool(has_text) == bool(has_results) or (has_text and len(text) > 2000):
            return self.json({"error": "bad_request"}, status_code=400)

        # 1.29: nhật ký trên máy chủ nhà (bật theo nhà) — ghi nền, không làm chậm câu trả lời
        nguoi = body.get("nguoiDung") if isinstance(body.get("nguoiDung"), str) else None
        base_row = {"loai": "ai", "luc": time.time()}
        if has_text:
            base_row["hoi"] = text.strip()[:2000]
        if has_results:
            base_row["ket_qua_app"] = [{"loi": bool(r.get("is_error")), "noi_dung": str(r.get("content", ""))[:300]}
                                       for r in results if isinstance(r, dict)][:10]

        def log(**kw):
            if cfg.get("nhat_ky"):
                hass.async_create_task(nhat_ky.ghi(hass, user, nguoi, [{**base_row, **kw}]))

        # App đã tự viết câu xác nhận (mọi lệnh điều khiển thành công) → chỉ ghi vào lịch sử, không gọi AI, không trừ lượt
        final = body.get("final")
        if has_results and isinstance(final, str) and final.strip():
            log(tra_loi=final.strip()[:500], model="local")
            cau_kq = history[-1].pop("_cau_kq", None) if history and isinstance(history[-1], dict) else None   # 1.31
            msgs = [*history, {"role": "user", "content": [*(cau_kq or []), *_tool_results(results)]},
                    {"role": "assistant", "content": [{"type": "text", "text": final.strip()[:500]}]}]
            return self.json({"history": json.dumps(msgs, ensure_ascii=False), "reply": final.strip()[:500], "toolCalls": [],
                              "usage": None, "costUSD": 0, "model": "local", "ms": 0})

        remaining = _take_quota(user.id if user else "?", int(cfg.get("daily_limit") or 200))
        if remaining is None:
            log(loi="daily_limit")
            return self.json({"error": "daily_limit"}, status_code=429)

        p = await hass.async_add_executor_job(_load_prompt)
        cau_chay = body.get("cau_chay")
        nhac_ok = bool(cfg.get("nhac")) and nhac.available(hass)   # 1.27: bật theo nhà, cần Spotify
        # 1.31: gói kỹ năng từ văn phòng (ky_nang.py) → lời dặn + công cụ; chưa có gói → bản đóng sẵn (ai_prompt.json) như trước
        kn = ky_nang.get(hass)
        goi = kn.goi if kn else None
        if goi:
            tools_goi = [t for t in goi["cong_cu"] if t["name"] != "tim_nhac" or nhac_ok]
            cau_tools = {t["name"]: (t["thao_tac"], t["co_dinh"]) for t in tools_goi if t["chay"] == "cau"}
            api_tools = [{"name": t["name"], "description": t["description"], "input_schema": t["input_schema"]} for t in tools_goi]
            system_txt = goi["system"]
            them = [*goi["ghi_chu"], *[t["loi_dan"] for t in tools_goi if t.get("loi_dan")]]
        else:
            allowed = {str(x) for x in cau_chay} & (ai_cong_cu.READ_ONLY | {"tim_nhac"}) if isinstance(cau_chay, list) else set()
            if not nhac_ok:
                allowed.discard("tim_nhac")
            cau_tools = {n: (n, {}) for n in allowed}
            api_tools = [*p["tools"], nhac.TOOL] if "tim_nhac" in allowed else p["tools"]
            system_txt = p["system"]
            them = [nhac.NOTE] if "tim_nhac" in allowed else []
        fresh = bool(cfg.get("trang_thai_san")) and "get_states" in cau_tools
        if fresh:   # 1.26: trạng thái mới ngay trong danh sách → AI khỏi gọi get_states cho thiết bị đã có
            context = ai_cong_cu.fresh_context(hass, context)
        nho = await thao_tac.loi_nhac(hass, user)   # 1.31: điều người dùng đã nhờ nhớ
        now = body.get("now")
        user_content = (f"[Bây giờ: {now}]\n{text.strip()}" if now else text.strip()) if has_text else _tool_results(results)
        # 1.31: kết quả công cụ cầu đã chạy cùng lượt (cất trong lịch sử, chờ app) phải đứng đầu tin kế tiếp
        last = history[-1] if history and isinstance(history[-1], dict) else None
        if last and last.get("role") == "assistant" and last.get("_cau_kq"):
            cau_kq = last.pop("_cau_kq")
            user_content = [*cau_kq, *(user_content if isinstance(user_content, list) else [{"type": "text", "text": user_content}])]
        messages = [*history, {"role": "user", "content": user_content}]
        payload = {
            "model": cfg.get("model") or "deepseek-v4.1-flash-req",
            "max_tokens": MAX_TOKENS,
            "system": [
                {"type": "text", "text": system_txt},
                {"type": "text", "text": _persona(request, user)},
                {"type": "text", "text": f"<thiet_bi>\n{context}\n</thiet_bi>", "cache_control": {"type": "ephemeral"}},
                *([{"type": "text", "text": _FRESH_NOTE}] if fresh else []),
                *[{"type": "text", "text": t} for t in them],
                *([{"type": "text", "text": nho}] if nho else []),
            ],
            "tools": api_tools,
            "messages": messages,
        }
        if cfg.get("effort") in ("low", "medium", "high"):   # 1.26: Claude 5.x — "low" cho trò chuyện nhanh; không đặt = như cũ
            payload["output_config"] = {"effort": cfg["effort"]}
        key = cfg["key"]
        base = (cfg.get("base_url") or "https://api.anthropic.com/v1").rstrip("/")
        headers = {"x-api-key": key, "Authorization": f"Bearer {key}", "anthropic-version": "2023-06-01",
                   "content-type": "application/json"}

        # 1.25: app cho phép cầu tự chạy công cụ chỉ-đọc (xem trạng thái, tìm thiết bị) → hỏi tiếp AI ngay trong cầu,
        # bớt mỗi lần một vòng app ↔ cầu và khỏi tải toàn bộ trạng thái nhà về điện thoại. App cũ không gửi → như cũ.
        full = body.get("vai") == "day_du"
        devs = ai_cong_cu.devices_from_context(context, full) if cau_tools else {}
        added: list = []
        cau_calls: list = []
        ran = 0
        total_ms = 0
        usage: dict = {}

        from homeassistant.helpers.aiohttp_client import async_get_clientsession
        sess = async_get_clientsession(hass)
        ctx = thao_tac.Ctx(devs, full, added, user)

        async def chay_cau(c) -> dict:
            tt, co_dinh = cau_tools[c["name"]]
            ket = await thao_tac.chay(hass, tt, {**(c["input"] or {}), **co_dinh}, ctx)
            cau_calls.append({"ten": c["name"], "vao": c["input"], "ra": str(ket)[:300]})
            return {"type": "tool_result", "tool_use_id": str(c["id"]), "content": ket}

        for step in range(_MAX_INNER + 1):
            if step == _MAX_INNER:
                payload["tool_choice"] = {"type": "none"}   # đã chạy đủ số vòng → buộc AI trả lời
            payload["messages"] = [{k: v for k, v in m.items() if not k.startswith("_")} if isinstance(m, dict) else m
                                   for m in messages]
            started = time.monotonic()
            try:
                async with sess.post(f"{base}/messages", json=payload, headers=headers, timeout=ClientTimeout(total=60)) as r:
                    data = await r.json(content_type=None)
                    status = r.status
            except Exception as e:  # noqa: BLE001
                _LOGGER.warning("Gọi AI lỗi: %s", e)
                log(loi=f"upstream: {str(e)[:150]}", cau_chay=cau_calls)
                return self.json({"error": "upstream"}, status_code=502)
            ms = int((time.monotonic() - started) * 1000)
            total_ms += ms
            if status != 200:
                msg = ((data or {}).get("error") or {}).get("message", "") if isinstance(data, dict) else ""
                _LOGGER.warning("AI trả %s: %s", status, msg[:200])
                log(loi=f"{status}: {msg[:200]}", cau_chay=cau_calls, ms=total_ms)
                if status in (429, 529):
                    return self.json({"error": "busy"}, status_code=503)
                if status == 400:
                    return self.json({"error": "bad_request", "detail": msg[:200]}, status_code=400)
                return self.json({"error": "upstream", "status": status}, status_code=502)
            for k, v in (data.get("usage") or {}).items():
                if isinstance(v, int):
                    usage[k] = usage.get(k, 0) + v

            content = data.get("content") or []
            stop = data.get("stop_reason")
            out = {"usage": usage, "model": data.get("model"), "ms": total_ms, "costUSD": 0, "remaining": remaining,
                   "cau_da_chay": ran, "them_thiet_bi": added}
            if stop in ("refusal", "max_tokens"):
                reply = ("Mình không làm được yêu cầu này. Bạn thử nói theo cách khác nhé." if stop == "refusal"
                         else "Câu trả lời bị cắt giữa chừng, bạn thử hỏi ngắn hơn nhé.")
                log(loi=stop, tra_loi=reply, cau_chay=cau_calls, ms=total_ms, model=data.get("model"), token=usage)
                return self.json({**out, "history": json.dumps(history, ensure_ascii=False), "reply": reply, "toolCalls": []})
            calls = [{"id": b.get("id"), "name": b.get("name"), "input": b.get("input") or {}}
                     for b in content if b.get("type") == "tool_use"]
            msg = {"role": "assistant", "content": content}
            messages.append(msg)
            cau_now = [c for c in calls if c["name"] in cau_tools]
            app_calls = [c for c in calls if c["name"] not in cau_tools]
            if cau_now and not app_calls and step < _MAX_INNER:
                messages.append({"role": "user", "content": [await chay_cau(c) for c in cau_now]})
                ran += len(cau_now)
                continue
            if cau_now:   # gọi lẫn với công cụ app: cầu chạy phần của mình, cất kết quả chờ app gửi kết quả phần còn lại
                msg["_cau_kq"] = [await chay_cau(c) for c in cau_now]
                ran += len(cau_now)
            calls = app_calls
            reply = "\n".join(b.get("text", "") for b in content if b.get("type") == "text").strip() or None
            _LOGGER.debug("AI %s: %d ms, cầu chạy %d, trả app %d lệnh", payload["model"], total_ms, ran, len(calls))
            log(tra_loi=(reply or "")[:2000], cau_chay=cau_calls, lenh_app=[{"ten": c["name"], "vao": c["input"]} for c in calls],
                ms=total_ms, model=data.get("model"), token=usage, buoc=step + 1)
            return self.json({**out, "history": json.dumps(messages, ensure_ascii=False), "reply": reply, "toolCalls": calls})
        return self.json({"error": "upstream"}, status_code=502)   # không tới đây


def _write_cfg(path: str, cfg: dict | None, keep_old: bool = True) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # 1.25.1: giữ bản cũ để khôi phục được ({"khoi_phuc": true}) — đổi nguồn AI không làm mất khoá cũ
    if keep_old and os.path.exists(path):
        os.replace(path, path + ".cu")
    if cfg is None:
        if os.path.exists(path):
            os.remove(path)
        return
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    os.replace(tmp, path)


class AISetupView(HomeAssistantView):
    """Quản trị đặt cổng AI cho nhà (cổng văn phòng Hatismart hoặc khoá riêng của showroom)."""
    url = "/api/hatismart/ai/cai-dat"
    name = "api:hatismart:ai_cai_dat"

    @staticmethod
    def _view(cfg: dict | None) -> dict:
        cfg = cfg or {}
        base = cfg.get("base_url") or ""
        return {"co_khoa": bool(cfg.get("key")), "base_url": base, "model": cfg.get("model", ""),
                "daily_limit": cfg.get("daily_limit"), "trang_thai_san": bool(cfg.get("trang_thai_san")), "effort": cfg.get("effort", ""), "nhac": bool(cfg.get("nhac")), "nhat_ky": bool(cfg.get("nhat_ky")), "ky_nang_url": cfg.get("ky_nang_url", ""), "kenh": cfg.get("kenh", "on_dinh"), "kieu": "van_phong" if str(cfg.get("key", "")).startswith("hsn_") else ("rieng" if cfg.get("key") else "")}

    async def get(self, request):
        u = request.get("hass_user")
        if not (u and u.is_admin):
            return self.json({"error": "chỉ quản trị"}, status_code=403)
        hass = request.app["hass"]
        cfg = await hass.async_add_executor_job(_load_cfg, hass.config.path("hatismart", "ai.json"))
        return self.json(self._view(cfg))

    async def post(self, request):
        u = request.get("hass_user")
        if not (u and u.is_admin):
            return self.json({"error": "chỉ quản trị"}, status_code=403)
        hass = request.app["hass"]
        try:
            body = await request.json()
        except ValueError:
            return self.json({"error": "dữ liệu sai"}, status_code=400)
        path = hass.config.path("hatismart", "ai.json")
        if body.get("khoi_phuc"):
            def _swap() -> dict | None:
                old = path + ".cu"
                if not os.path.exists(old):
                    return None
                tmp = path + ".doi"
                if os.path.exists(path):
                    os.replace(path, tmp)
                os.replace(old, path)
                if os.path.exists(tmp):
                    os.replace(tmp, old)
                global _cfg_cache
                _cfg_cache = (0.0, None)
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            cfg = await hass.async_add_executor_job(_swap)
            if cfg is None:
                return self.json({"error": "không có bản cũ"}, status_code=404)
            _LOGGER.info("Cổng AI khôi phục bản cũ bởi %s", u.name)
            return self.json(self._view(cfg))
        if any(k in body for k in ("trang_thai_san", "effort", "nhac", "nhat_ky", "ky_nang_url", "kenh")) and not body.get("key"):   # 1.26: chỉ đổi tuỳ chọn, giữ khoá + bản cũ
            cur = await hass.async_add_executor_job(_load_cfg, path)
            if not cur:
                return self.json({"error": "chưa có cổng AI"}, status_code=404)
            cfg = dict(cur)
            if "trang_thai_san" in body:
                cfg["trang_thai_san"] = bool(body["trang_thai_san"])
            if "nhac" in body:
                cfg["nhac"] = bool(body["nhac"])
            if "nhat_ky" in body:   # 1.29: lưu lịch sử chat + nhật ký trên máy chủ nhà
                cfg["nhat_ky"] = bool(body["nhat_ky"])
            if "ky_nang_url" in body:   # 1.31: nơi tải gói kỹ năng (cổng AI văn phòng), "" = tắt (dùng bản đóng sẵn)
                url = str(body["ky_nang_url"] or "").strip().rstrip("/")
                if url and not url.startswith(("http://", "https://")):
                    return self.json({"error": "ky_nang_url phải là http/https"}, status_code=400)
                cfg["ky_nang_url"] = url
            if "kenh" in body:
                if body["kenh"] not in ("thu", "on_dinh"):
                    return self.json({"error": "kenh: thu | on_dinh"}, status_code=400)
                cfg["kenh"] = body["kenh"]
            if "effort" in body:
                if body["effort"] in ("low", "medium", "high"):
                    cfg["effort"] = body["effort"]
                else:
                    cfg.pop("effort", None)
            await hass.async_add_executor_job(_write_cfg, path, cfg, False)
            if ("ky_nang_url" in body or "kenh" in body) and ky_nang.get(hass):
                await ky_nang.get(hass).tai()
            _LOGGER.info("Cổng AI: trang_thai_san=%s effort=%s nhac=%s nhat_ky=%s bởi %s", cfg.get("trang_thai_san"), cfg.get("effort"),
                         cfg.get("nhac"), cfg.get("nhat_ky"), u.name)
            return self.json(self._view(cfg))
        if body.get("xoa"):
            await hass.async_add_executor_job(_write_cfg, path, None)
            return self.json(self._view(None))
        base, key = str(body.get("base_url") or "").strip().rstrip("/"), str(body.get("key") or "").strip()
        if not base.startswith(("https://", "http://")) or not key:
            return self.json({"error": "cần base_url (http/https) và key"}, status_code=400)
        cfg = {"base_url": base, "key": key}
        if body.get("model"):
            cfg["model"] = str(body["model"])
        if body.get("daily_limit"):
            cfg["daily_limit"] = int(body["daily_limit"])
        cur = await hass.async_add_executor_job(_load_cfg, path)
        cfg["trang_thai_san"] = bool(body["trang_thai_san"]) if "trang_thai_san" in body else bool((cur or {}).get("trang_thai_san"))
        if (cur or {}).get("effort") and "effort" not in body:
            cfg["effort"] = cur["effort"]
        cfg["nhac"] = bool(body["nhac"]) if "nhac" in body else bool((cur or {}).get("nhac"))
        cfg["nhat_ky"] = bool(body["nhat_ky"]) if "nhat_ky" in body else bool((cur or {}).get("nhat_ky"))
        for k in ("ky_nang_url", "kenh"):   # 1.31: đổi cổng AI không làm mất nơi tải gói kỹ năng
            if (cur or {}).get(k):
                cfg[k] = cur[k]
        await hass.async_add_executor_job(_write_cfg, path, cfg)
        _LOGGER.info("Cổng AI đổi bởi %s → %s", u.name, base)
        return self.json(self._view(cfg))
