import argparse
import asyncio
import json
import sys
import threading
import time
from typing import Any, Dict, List

try:
    from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
    from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen
    from PySide6.QtWidgets import QApplication, QWidget
except ImportError as exc:
    print(f"PySide6 未安裝，無法啟動桌面透明雷射層（不影響手機網頁觀看與觸控）：{exc}")
    sys.exit(0)

import websockets


class SharedOverlayState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.screen = {"x": 0, "y": 0, "width": 1920, "height": 1080}
        self.scope = "full"
        self.target_window = None
        self.lasers: List[Dict[str, Any]] = []
        self.strokes: List[Dict[str, Any]] = []
        self.ripples: List[Dict[str, Any]] = []
        self.trails: Dict[str, List[Dict[str, float]]] = {}


def start_ws_listener(port: int, shared: SharedOverlayState) -> None:
    async def run() -> None:
        uri = f"ws://127.0.0.1:{port}/ws/overlay"
        while True:
            try:
                async with websockets.connect(uri) as ws:
                    async for raw in ws:
                        msg = json.loads(raw)
                        if msg.get("type") == "overlay_state":
                            now = time.time()
                            with shared.lock:
                                shared.screen = msg.get("screen") or shared.screen
                                shared.scope = msg.get("scope", "full")
                                shared.target_window = msg.get("target_window")
                                shared.lasers = msg.get("lasers") or []
                                shared.strokes = msg.get("strokes") or []
                                shared.ripples = msg.get("ripples") or []
                                active_ids = set()
                                for l in shared.lasers:
                                    uid = l.get("user_id", "")
                                    active_ids.add(uid)
                                    tr = shared.trails.setdefault(uid, [])
                                    tr.append({"gx": float(l["gx"]), "gy": float(l["gy"]), "t": now})
                                    shared.trails[uid] = [p for p in tr[-14:] if now - p["t"] < 0.35]
                                for uid in list(shared.trails.keys()):
                                    if uid not in active_ids:
                                        shared.trails.pop(uid, None)
            except Exception:
                await asyncio.sleep(1.0)

    def thread_entry() -> None:
        asyncio.run(run())

    t = threading.Thread(target=thread_entry, daemon=True)
    t.start()


class LaserOverlayWindow(QWidget):
    def __init__(self, shared: SharedOverlayState) -> None:
        super().__init__()
        self.shared = shared

        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.Tool
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        screen = QApplication.primaryScreen()
        if screen is not None:
            self.setGeometry(screen.geometry())
        else:
            self.setGeometry(0, 0, 1280, 720)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update)
        self.timer.start(33)  # ~30 FPS

    def paintEvent(self, _event) -> None:
        now = time.time()
        with self.shared.lock:
            scr = dict(self.shared.screen)
            scope = self.shared.scope
            target_win = dict(self.shared.target_window) if self.shared.target_window else None
            lasers = list(self.shared.lasers)
            strokes = list(self.shared.strokes)
            ripples = list(self.shared.ripples)
            trails = {k: list(v) for k, v in self.shared.trails.items()}

        w_px = max(1, self.width())
        h_px = max(1, self.height())
        sx = w_px / float(max(1, scr["width"]))
        sy = h_px / float(max(1, scr["height"]))

        def to_local(gx: float, gy: float) -> QPointF:
            return QPointF((gx - scr["x"]) * sx, (gy - scr["y"]) * sy)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Draw subtle corner brackets when locked to a specific window
        if scope == "window" and target_win:
            tl = to_local(target_win["x"], target_win["y"])
            br = to_local(target_win["x"] + target_win["width"], target_win["y"] + target_win["height"])
            pen = QPen(QColor(37, 99, 235, 190), 3)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(tl, br), 8, 8)

        # Draw highlight strokes
        for s in strokes:
            pts = s.get("points") or []
            if len(pts) < 2:
                continue
            alpha = 1.0
            if not s.get("persist"):
                age = now - float(s.get("created_at", now))
                if age > 4.5:
                    continue
                if age > 3.5:
                    alpha = max(0.0, 1.0 - (age - 3.5) / 1.0)
            color = QColor(s.get("color", "#ef4444"))
            color.setAlphaF(alpha)
            pen = QPen(color, float(s.get("width", 4)), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            path = QPainterPath()
            p0 = to_local(pts[0]["gx"], pts[0]["gy"])
            path.moveTo(p0)
            for p in pts[1:]:
                path.lineTo(to_local(p["gx"], p["gy"]))
            painter.drawPath(path)

        # Draw touch ripples
        for r in ripples:
            age = now - float(r.get("created_at", now))
            if age > 0.65:
                continue
            prog = age / 0.65
            center = to_local(r["gx"], r["gy"])
            color = QColor(r.get("color", "#2563eb"))
            color.setAlphaF(max(0.0, 1.0 - prog))
            painter.setPen(QPen(color, 3))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            rad = 8.0 + prog * 26.0
            painter.drawEllipse(center, rad, rad)

        # Draw live lasers + comet trails + name tags
        font = QFont("Sans Serif", 10, QFont.Weight.Bold)
        painter.setFont(font)
        for l in lasers:
            uid = l.get("user_id", "")
            color = QColor(l.get("color", "#ef4444"))
            trail = trails.get(uid, [])
            if len(trail) > 1:
                for i in range(1, len(trail)):
                    ratio = i / float(len(trail))
                    tc = QColor(color)
                    tc.setAlphaF(ratio * 0.55)
                    painter.setPen(QPen(tc, 2.0 + ratio * 4.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    painter.drawLine(to_local(trail[i - 1]["gx"], trail[i - 1]["gy"]), to_local(trail[i]["gx"], trail[i]["gy"]))

            pt = to_local(l["gx"], l["gy"])
            halo = QColor(color)
            halo.setAlphaF(0.25)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(halo))
            painter.drawEllipse(pt, 14, 14)

            painter.setBrush(QBrush(color))
            painter.drawEllipse(pt, 6, 6)
            painter.setBrush(QBrush(QColor(255, 255, 255)))
            painter.drawEllipse(pt, 2.2, 2.2)

            name = str(l.get("name", ""))
            if name:
                fm = painter.fontMetrics()
                tw = fm.horizontalAdvance(name) + 12
                th = 22
                rx = min(w_px - tw - 6, max(6.0, pt.x() + 12))
                ry = max(6.0, pt.y() - 11)
                painter.setBrush(QBrush(color))
                painter.drawRoundedRect(QRectF(rx, ry, tw, th), 6, 6)
                painter.setPen(QColor(255, 255, 255))
                painter.drawText(QRectF(rx, ry, tw, th), Qt.AlignmentFlag.AlignCenter, name)

        painter.end()


def main() -> None:
    parser = argparse.ArgumentParser(description="AirPointer Transparent Click-Through Desktop Overlay")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    shared = SharedOverlayState()
    start_ws_listener(args.port, shared)

    app = QApplication(sys.argv)
    win = LaserOverlayWindow(shared)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
