"""Thông số máy chủ nhà cho thẻ "Máy chủ" ở trang chủ app: % CPU, RAM, ổ đĩa, nhiệt độ CPU, thời gian chạy.

GET /api/hatismart/may-chu (mọi người dùng đã đăng nhập) — đọc thẳng /proc, /sys (máy chủ dùng chung nhân Linux với HA
nên là số của cả máy, chạy được trên HA OS lẫn Docker), không cần cài System Monitor.
"""
from __future__ import annotations

import glob
import os
import shutil
import time

from homeassistant.components.http import HomeAssistantView
from homeassistant.const import __version__ as HA_VERSION


def _cpu_times() -> tuple[int, int]:
    with open("/proc/stat") as f:
        p = [int(x) for x in f.readline().split()[1:]]
    idle = p[3] + (p[4] if len(p) > 4 else 0)
    return sum(p), idle


def _doc(config_dir: str) -> dict:
    t1, i1 = _cpu_times()
    time.sleep(0.4)
    t2, i2 = _cpu_times()
    cpu = 100.0 * (1 - (i2 - i1) / max(1, t2 - t1))
    mem = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            mem[k] = int(v.split()[0])
    total = mem.get("MemTotal", 0)
    avail = mem.get("MemAvailable", mem.get("MemFree", 0))
    du = shutil.disk_usage(config_dir)
    temps = []
    for z in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            typ = open(os.path.join(os.path.dirname(z), "type")).read().strip().lower()
            v = int(open(z).read().strip()) / 1000
            if 10 < v < 120:
                temps.append((0 if any(k in typ for k in ("cpu", "x86_pkg", "soc", "core")) else 1, v))
        except (OSError, ValueError):
            continue
    for h in glob.glob("/sys/class/hwmon/hwmon*/temp*_input"):
        try:
            name = open(os.path.join(os.path.dirname(h), "name")).read().strip().lower()
            v = int(open(h).read().strip()) / 1000
            if 10 < v < 120 and name in ("coretemp", "k10temp", "cpu_thermal", "zenpower"):
                temps.append((0, v))
        except (OSError, ValueError):
            continue
    temps.sort()
    with open("/proc/uptime") as f:
        up = float(f.read().split()[0])
    return {
        "cpu_pct": round(cpu, 1), "so_nhan": os.cpu_count() or 1,
        "ram_pct": round(100 * (1 - avail / total), 1) if total else None, "ram_gb": round(total / 1048576, 1),
        "dia_pct": round(100 * du.used / du.total, 1), "dia_gb": round(du.total / 1e9),
        "nhiet_do": round(temps[0][1], 1) if temps else None,
        "chay_giay": int(up), "ha": HA_VERSION,
    }


class MayChuView(HomeAssistantView):
    url = "/api/hatismart/may-chu"
    name = "api:hatismart:may_chu"

    async def get(self, request):
        hass = request.app["hass"]
        try:
            return self.json(await hass.async_add_executor_job(_doc, hass.config.config_dir))
        except Exception as e:  # noqa: BLE001
            return self.json({"error": str(e)}, status_code=500)


VIEWS = [MayChuView]
