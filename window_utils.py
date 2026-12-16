import io
import os
import platform
import shutil
import socket
import subprocess
import time
from typing import Dict, List, Optional, Tuple

from PIL import Image, ImageDraw

try:
    import mss
except Exception:
    mss = None


def get_lan_ip() -> str:
    """Detect the local LAN IP address so phones on the same Wi-Fi can connect."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.5)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    return "127.0.0.1"


def has_gui_display() -> bool:
    sys_name = platform.system()
    if sys_name in ("Windows", "Darwin"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def get_screen_geometry() -> Dict[str, int]:
    """Return primary screen geometry {x, y, width, height}."""
    if mss is not None and has_gui_display():
        try:
            with getattr(mss, "MSS", mss.mss)() as sct:
                mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                return {
                    "x": int(mon["left"]),
                    "y": int(mon["top"]),
                    "width": int(mon["width"]),
                    "height": int(mon["height"]),
                }
        except Exception:
            pass
    return {"x": 0, "y": 0, "width": 1280, "height": 720}


def list_open_windows() -> List[Dict]:
    """Enumerate visible desktop windows across Windows, macOS, and Linux X11."""
    sys_name = platform.system()
    windows: List[Dict] = []

    if sys_name == "Windows":
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            dwmapi = getattr(ctypes.windll, "dwmapi", None)

            EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

            def callback(hwnd, _lparam):
                if not user32.IsWindowVisible(hwnd):
                    return True
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                # Skip cloaked UWP background windows if dwmapi is available
                if dwmapi is not None:
                    cloaked = ctypes.c_int(0)
                    if dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0:
                        if cloaked.value != 0:
                            return True
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip()
                if not title or title in ("Program Manager", "Settings", "Windows Input Experience"):
                    return True
                rect = wintypes.RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return True
                w = rect.right - rect.left
                h = rect.bottom - rect.top
                if w < 150 or h < 120:
                    return True
                windows.append({
                    "id": f"win_{hwnd}",
                    "title": title[:80],
                    "x": int(rect.left),
                    "y": int(rect.top),
                    "width": int(w),
                    "height": int(h),
                })
                return True

            user32.EnumWindows(EnumWindowsProc(callback), 0)
        except Exception:
            pass

    elif sys_name == "Darwin":
        # Prefer Quartz if installed, otherwise AppleScript fallback
        used_quartz = False
        try:
            import Quartz  # type: ignore

            opts = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
            info_list = Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID)
            for item in info_list:
                layer = item.get("kCGWindowLayer", 999)
                if layer != 0:
                    continue
                owner = str(item.get("kCGWindowOwnerName", "")).strip()
                name = str(item.get("kCGWindowName", "")).strip()
                bounds = item.get("kCGWindowBounds", {})
                w = int(bounds.get("Width", 0))
                h = int(bounds.get("Height", 0))
                if w < 150 or h < 120:
                    continue
                title = f"{owner} - {name}" if name else owner
                if not title:
                    continue
                windows.append({
                    "id": f"win_{item.get('kCGWindowNumber')}",
                    "title": title[:80],
                    "x": int(bounds.get("X", 0)),
                    "y": int(bounds.get("Y", 0)),
                    "width": w,
                    "height": h,
                })
            used_quartz = True
        except Exception:
            pass

        if not used_quartz:
            try:
                script = '''
                tell application "System Events"
                    set outList to {}
                    repeat with p in (every process whose visible is true)
                        set pName to name of p
                        try
                            repeat with w in (every window of p)
                                set wTitle to name of w
                                set {wx, wy} to position of w
                                set {ww, wh} to size of w
                                if ww > 150 and wh > 120 then
                                    set end of outList to pName & "||" & wTitle & "||" & wx & "||" & wy & "||" & ww & "||" & wh
                                end if
                            end repeat
                        end try
                    end repeat
                    set AppleScript's text item delimiters to "\n"
                    return outList as string
                end tell
                '''
                res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=2.5)
                if res.returncode == 0:
                    for idx, line in enumerate(res.stdout.splitlines()):
                        parts = line.split("||")
                        if len(parts) == 6:
                            p_name, w_title, wx, wy, ww, wh = parts
                            title = f"{p_name} - {w_title}" if w_title.strip() else p_name
                            windows.append({
                                "id": f"mac_{idx}_{hash(title) & 0xffff}",
                                "title": title[:80],
                                "x": int(float(wx)),
                                "y": int(float(wy)),
                                "width": int(float(ww)),
                                "height": int(float(wh)),
                            })
            except Exception:
                pass

    else:
        # Linux X11 via wmctrl if available
        if shutil.which("wmctrl") and has_gui_display():
            try:
                res = subprocess.run(["wmctrl", "-lG"], capture_output=True, text=True, timeout=2.0)
                if res.returncode == 0:
                    for line in res.stdout.splitlines():
                        parts = line.split(None, 7)
                        if len(parts) >= 8:
                            wid, desktop, wx, wy, ww, wh, _host, title = parts
                            if desktop == "-1":
                                continue
                            w, h = int(ww), int(wh)
                            if w < 150 or h < 120:
                                continue
                            windows.append({
                                "id": wid,
                                "title": title.strip()[:80],
                                "x": int(wx),
                                "y": int(wy),
                                "width": w,
                                "height": h,
                            })
            except Exception:
                pass

    return windows


def _render_headless_frame(screen: Dict[str, int], region: Optional[Dict[str, int]], status_note: str) -> bytes:
    """Fallback synthetic JPEG frame when running in headless environment (no display attached)."""
    w = region["width"] if region else screen["width"]
    h = region["height"] if region else screen["height"]
    w = max(640, min(1280, w))
    h = max(360, min(800, h))
    img = Image.new("RGB", (w, h), (22, 27, 34))
    draw = ImageDraw.Draw(img)

    # Window card preview
    draw.rectangle([36, 36, w - 36, h - 36], fill=(33, 38, 45), outline=(56, 139, 253), width=2)
    draw.rectangle([36, 36, w - 36, 76], fill=(48, 54, 61))
    draw.text((54, 50), f"AirPointer Screen Stream (Headless / Fallback) - {time.strftime('%H:%M:%S')}", fill=(240, 246, 252))
    draw.text((54, 102), f"Capture Bounds: {w} x {h}", fill=(139, 148, 158))
    draw.text((54, 132), status_note, fill=(126, 231, 135))
    draw.rectangle([54, 175, w - 54, h - 60], fill=(13, 17, 23), outline=(48, 54, 61), width=1)
    draw.text((74, 200), "On Windows / macOS / X11 desktop, this area streams your real screen via mss.", fill=(201, 209, 217))

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=68)
    return buf.getvalue()


def capture_jpeg(
    region: Optional[Dict[str, int]] = None,
    quality: int = 62,
    max_width: int = 1280,
    status_note: str = "Ready",
) -> Tuple[bytes, Dict[str, int]]:
    """Capture screen or specific window region as compressed JPEG bytes plus actual captured bounds."""
    screen = get_screen_geometry()
    if region is not None:
        left = max(screen["x"], int(region["x"]))
        top = max(screen["y"], int(region["y"]))
        right = min(screen["x"] + screen["width"], int(region["x"]) + int(region["width"]))
        bottom = min(screen["y"] + screen["height"], int(region["y"]) + int(region["height"]))
        cap_region = {
            "left": left,
            "top": top,
            "width": max(160, right - left),
            "height": max(120, bottom - top),
        }
    else:
        cap_region = {
            "left": screen["x"],
            "top": screen["y"],
            "width": screen["width"],
            "height": screen["height"],
        }

    bounds = {
        "x": cap_region["left"],
        "y": cap_region["top"],
        "width": cap_region["width"],
        "height": cap_region["height"],
    }

    if mss is not None and has_gui_display():
        try:
            with mss.mss() as sct:
                shot = sct.grab(cap_region)
                img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                if img.width > max_width:
                    ratio = max_width / float(img.width)
                    new_h = max(1, int(img.height * ratio))
                    img = img.resize((max_width, new_h), Image.Resampling.BILINEAR)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=quality, optimize=True)
                return buf.getvalue(), bounds
        except Exception:
            pass

    return _render_headless_frame(screen, bounds, status_note), bounds


class InputController:
    """Lazy-initialized OS input automation wrapper with Unicode paste fallback."""

    def __init__(self) -> None:
        self._pag = None
        self._init_attempted = False

    def _get_pag(self):
        if not self._init_attempted:
            self._init_attempted = True
            if has_gui_display():
                try:
                    import pyautogui

                    pyautogui.FAILSAFE = False
                    pyautogui.PAUSE = 0
                    self._pag = pyautogui
                except Exception:
                    self._pag = None
        return self._pag

    def click(self, x: int, y: int) -> bool:
        pag = self._get_pag()
        if pag is None:
            return False
        pag.click(x=x, y=y)
        return True

    def mouse_down(self, x: int, y: int) -> bool:
        pag = self._get_pag()
        if pag is None:
            return False
        pag.moveTo(x, y)
        pag.mouseDown(x=x, y=y)
        return True

    def move_to(self, x: int, y: int) -> bool:
        pag = self._get_pag()
        if pag is None:
            return False
        pag.moveTo(x, y)
        return True

    def mouse_up(self, x: int, y: int) -> bool:
        pag = self._get_pag()
        if pag is None:
            return False
        pag.mouseUp(x=x, y=y)
        return True

    def scroll(self, x: int, y: int, clicks: int) -> bool:
        pag = self._get_pag()
        if pag is None:
            return False
        pag.moveTo(x, y)
        pag.scroll(clicks)
        return True

    def send_key(self, key_name: str) -> bool:
        pag = self._get_pag()
        if pag is None:
            return False
        if key_name == "ctrl_c":
            mod = "command" if platform.system() == "Darwin" else "ctrl"
            pag.hotkey(mod, "c")
            return True
        key_map = {
            "enter": "enter",
            "space": "space",
            "up": "up",
            "down": "down",
            "esc": "escape",
            "backspace": "backspace",
        }
        mapped = key_map.get(key_name)
        if mapped:
            pag.press(mapped)
            return True
        return False

    def type_text(self, text: str) -> bool:
        pag = self._get_pag()
        if pag is None:
            return False
        # Pure ASCII can be typed directly; Unicode/Chinese uses clipboard paste
        if text.isascii():
            pag.write(text, interval=0.01)
            return True
        sys_name = platform.system()
        try:
            if sys_name == "Darwin":
                subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
                pag.hotkey("command", "v")
                return True
            elif sys_name == "Windows":
                ps = f"Set-Clipboard -Value '{text.replace(chr(39), chr(39)*2)}'"
                subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True)
                pag.hotkey("ctrl", "v")
                return True
            elif shutil.which("xclip"):
                subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode("utf-8"), check=True)
                pag.hotkey("ctrl", "v")
                return True
        except Exception:
            pass
        return False
