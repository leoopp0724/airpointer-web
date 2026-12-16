import os
import platform
import re
import shutil
import subprocess
import threading
import urllib.request
from pathlib import Path
from typing import Callable, Optional

TRYCLOUDFLARE_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


def _cloudflared_binary_name() -> str:
    return "cloudflared.exe" if platform.system() == "Windows" else "cloudflared"


def _cloudflared_download_url() -> Optional[str]:
    sys_name = platform.system()
    mach = platform.machine().lower()
    if sys_name == "Windows":
        if "arm" in mach:
            return None
        return "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
    if sys_name == "Darwin":
        arch = "arm64" if "arm" in mach or "aarch64" in mach else "amd64"
        return f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-{arch}.tgz"
    if sys_name == "Linux":
        arch = "arm64" if "arm" in mach or "aarch64" in mach else "amd64"
        return f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-{arch}"
    return None


def ensure_cloudflared(status_cb: Optional[Callable[[str], None]] = None) -> Optional[str]:
    """Find existing cloudflared binary or download it into ~/.airpointer/bin."""
    found = shutil.which(_cloudflared_binary_name())
    if found:
        return found

    bin_dir = Path.home() / ".airpointer" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / _cloudflared_binary_name()
    if target.exists() and target.stat().st_size > 1_000_000:
        return str(target)

    url = _cloudflared_download_url()
    if not url:
        return None

    if status_cb:
        status_cb("正在下載免安裝 Cloudflare 穿透元件...")

    try:
        if url.endswith(".tgz"):
            import tarfile
            tgz_path = bin_dir / "cloudflared.tgz"
            urllib.request.urlretrieve(url, tgz_path)
            with tarfile.open(tgz_path, "r:gz") as tf:
                tf.extractall(bin_dir)
            tgz_path.unlink(missing_ok=True)
        else:
            urllib.request.urlretrieve(url, target)

        if platform.system() != "Windows" and target.exists():
            os.chmod(target, 0o755)
        if target.exists():
            return str(target)
    except Exception:
        return None
    return None


class TunnelManager:
    """Manages a background cloudflared Quick Tunnel subprocess."""

    def __init__(self) -> None:
        self.proc: Optional[subprocess.Popen] = None
        self.url: Optional[str] = None
        self._stop_event = threading.Event()

    def start(
        self,
        local_port: int,
        on_url: Callable[[str], None],
        on_status: Callable[[str], None],
    ) -> None:
        def worker() -> None:
            on_status("正在檢查外網穿透工具...")
            binary = ensure_cloudflared(on_status)
            if not binary:
                on_status("無法取得 cloudflared，目前僅使用區網模式")
                return

            if self._stop_event.is_set():
                return

            on_status("正在建立加密外網穿透通道（約 3～5 秒）...")
            creationflags = 0
            if platform.system() == "Windows":
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

            try:
                self.proc = subprocess.Popen(
                    [binary, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{local_port}"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=creationflags,
                )
            except Exception as exc:
                on_status(f"無法啟動外網穿透：{exc}")
                return

            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                if self._stop_event.is_set():
                    break
                m = TRYCLOUDFLARE_RE.search(line)
                if m and not self.url:
                    self.url = m.group(0)
                    on_url(self.url)
                    on_status("外網穿透已連線（手機用 4G/5G 即可掃碼）")

            if not self.url and not self._stop_event.is_set():
                on_status("外網穿透連線中斷或被校網封鎖，已切換回區網模式")

        t = threading.Thread(target=worker, daemon=True)
        t.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self.proc is not None:
            try:
                self.proc.terminate()
            except Exception:
                pass
            self.proc = None
