"""Server health snapshot for the admin panel (CPU, RAM, disk, uptime)."""
import os
import shutil
import time

import config

try:
    import psutil
except Exception:
    psutil = None


def _bar(percent: float, width: int = 10) -> str:
    pct = max(0.0, min(100.0, float(percent)))
    filled = int(round(width * pct / 100))
    return "█" * filled + "░" * (width - filled)


def _fmt_bytes(num: float) -> str:
    num = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024:
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} PB"


def _fmt_uptime(seconds: float) -> str:
    seconds = int(seconds)
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if h:
        parts.append(f"{h}h")
    parts.append(f"{m}m")
    return " ".join(parts)


def _cpu_percent() -> float | None:
    if psutil:
        return psutil.cpu_percent(interval=0.3)
    return None


def _load_avg() -> tuple[float, float, float] | None:
    try:
        return os.getloadavg()
    except (OSError, AttributeError):
        return None


def snapshot() -> str:
    lines = ["🖥 <b>Server status</b>\n"]

    cpu = _cpu_percent()
    cores = (psutil.cpu_count(logical=True) if psutil else os.cpu_count()) or 0
    if cpu is not None:
        lines.append(f"⚙️ CPU: {_bar(cpu)} {cpu:.0f}%  ({cores} cores)")
    else:
        lines.append(f"⚙️ CPU: {cores} cores")
    load = _load_avg()
    if load:
        lines.append(f"   Load avg: {load[0]:.2f}, {load[1]:.2f}, {load[2]:.2f}")

    if psutil:
        vm = psutil.virtual_memory()
        lines.append(
            f"🧠 RAM: {_bar(vm.percent)} {vm.percent:.0f}%\n"
            f"   {_fmt_bytes(vm.used)} / {_fmt_bytes(vm.total)} "
            f"(free {_fmt_bytes(vm.available)})"
        )
        sw = psutil.swap_memory()
        if sw.total:
            lines.append(f"💾 Swap: {_bar(sw.percent)} {sw.percent:.0f}%  "
                         f"({_fmt_bytes(sw.used)} / {_fmt_bytes(sw.total)})")
    else:
        lines.append("🧠 RAM: (install psutil for details)")

    try:
        path = config.DOWNLOAD_DIR if os.path.isdir(config.DOWNLOAD_DIR) else "."
        du = shutil.disk_usage(path)
        pct = du.used / du.total * 100 if du.total else 0
        lines.append(
            f"📀 Disk: {_bar(pct)} {pct:.0f}%\n"
            f"   {_fmt_bytes(du.used)} / {_fmt_bytes(du.total)} "
            f"(free {_fmt_bytes(du.free)})"
        )
    except Exception:
        pass

    if psutil:
        try:
            uptime = time.time() - psutil.boot_time()
            lines.append(f"⏱ Uptime: {_fmt_uptime(uptime)}")
        except Exception:
            pass
        try:
            proc = psutil.Process()
            rss = proc.memory_info().rss
            threads = proc.num_threads()
            lines.append(f"🤖 Bot process: {_fmt_bytes(rss)} RAM · {threads} threads")
        except Exception:
            pass

    try:
        import downloader as dl
        cap = config.MAX_CONCURRENT_DOWNLOADS
        running = cap - dl._DL_SEM._value
        waiting = dl._waiting
        lines.append(f"📥 Downloads: {running}/{cap} running · {waiting} queued")
    except Exception:
        pass

    if not psutil:
        lines.append("\n<i>Tip: pip install psutil for full CPU/RAM metrics.</i>")

    return "\n".join(lines)
