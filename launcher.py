import argparse
import os
import random
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path


def find_free_port(preferred: int = 8765) -> int:
    for port in [preferred] + list(range(preferred + 1, preferred + 20)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    return preferred


def main() -> None:
    if "--overlay-worker" in sys.argv:
        # Remove flag so overlay.py argparse parses --port cleanly
        sys.argv = [sys.argv[0]] + [a for a in sys.argv[1:] if a != "--overlay-worker"]
        import overlay
        overlay.main()
        return

    parser = argparse.ArgumentParser(description="AirPointer Portable Launcher")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--pin", type=str, default="", help="Room PIN (auto-generated when --tunnel is enabled)")
    parser.add_argument("--no-tunnel", action="store_true", help="Disable automatic Cloudflare Quick Tunnel")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open host dashboard in browser")
    parser.add_argument("--no-overlay", action="store_true", help="Do not launch transparent desktop overlay")
    parser.add_argument("--fps", type=int, default=12)
    args = parser.parse_args()

    port = find_free_port(args.port)
    use_tunnel = not args.no_tunnel
    pin = args.pin.strip()
    if use_tunnel and not pin:
        pin = f"{random.randint(1000, 9999)}"

    import uvicorn
    from server import RoomState, create_app
    from tunnel_helper import TunnelManager
    from window_utils import has_gui_display

    room = RoomState(port=port, pin=pin, fps=args.fps)
    app = create_app(room)
    tunnel_mgr = TunnelManager()

    if use_tunnel:
        room.tunnel_status = "正在啟動外網穿透通道..."

        def on_url(url: str) -> None:
            room.public_url = url
            room.tunnel_status = "外網穿透已連線（手機用 4G/5G 即可掃碼）"
            room.add_event(f"外網通道已就緒：{url}")
            room.request_state_broadcast()

        def on_status(msg: str) -> None:
            room.tunnel_status = msg
            room.request_state_broadcast()

        tunnel_mgr.start(port, on_url=on_url, on_status=on_status)
    else:
        room.tunnel_status = "僅使用本機區網模式（未啟用外網穿透）"

    overlay_proc = None
    if not args.no_overlay and has_gui_display():
        try:
            if getattr(sys, "frozen", False):
                cmd = [sys.executable, "--overlay-worker", "--port", str(port)]
            else:
                cmd = [sys.executable, str(Path(__file__).resolve()), "--overlay-worker", "--port", str(port)]
            overlay_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            overlay_proc = None

    if not args.no_browser:
        def open_host() -> None:
            time.sleep(1.4)
            try:
                webbrowser.open(f"http://127.0.0.1:{port}/host")
            except Exception:
                pass

        threading.Thread(target=open_host, daemon=True).start()

    print("\n" + "=" * 58)
    print(" AirPointer 已啟動！")
    print(f" 電腦控制台 : http://127.0.0.1:{port}/host")
    if pin:
        print(f" 安全 PIN 碼: {pin}")
    print(" 提示：請稍候 3~5 秒，控制台會自動顯示外網 QR Code")
    print("=" * 58 + "\n")

    try:
        uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")
    finally:
        tunnel_mgr.stop()
        if overlay_proc is not None:
            try:
                overlay_proc.terminate()
            except Exception:
                pass


if __name__ == "__main__":
    main()
