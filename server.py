import argparse
import asyncio
import io
import json
import os
import subprocess
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import qrcode
import uvicorn
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from window_utils import (
    InputController,
    capture_jpeg,
    get_lan_ip,
    get_screen_geometry,
    has_gui_display,
    list_open_windows,
)

BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
STATIC_DIR = BASE_DIR / "static"


class HostConfigPatch(BaseModel):
    scope: Optional[str] = None
    target_window_id: Optional[str] = None
    freeze_touch: Optional[bool] = None
    pin: Optional[str] = None
    public_url: Optional[str] = None
    fps: Optional[int] = None


class UserPermissionPatch(BaseModel):
    can_laser: Optional[bool] = None
    can_touch: Optional[bool] = None
    kick: Optional[bool] = None


class RoomState:
    def __init__(self, port: int = 8765, pin: str = "", public_url: str = "", fps: int = 12) -> None:
        self.port = port
        self.lan_ip = get_lan_ip()
        self.public_url = public_url.strip()
        self.tunnel_status = ""
        self.pin = pin.strip()
        self.fps = max(2, min(25, fps))

        self.screen = get_screen_geometry()
        self.scope = "full"  # 'full' | 'window'
        self.target_window_id: Optional[str] = None
        self.windows: List[Dict[str, Any]] = []
        self.freeze_touch = False

        self.clients: Dict[str, Dict[str, Any]] = {}
        self.client_sockets: Dict[str, WebSocket] = {}
        self.host_sockets: Set[WebSocket] = set()
        self.overlay_sockets: Set[WebSocket] = set()

        self.lasers: Dict[str, Dict[str, Any]] = {}
        self.strokes: List[Dict[str, Any]] = []
        self.ripples: List[Dict[str, Any]] = []
        self.events: List[str] = []
        self.drag_lock: Optional[Dict[str, Any]] = None
        self.current_bounds: Dict[str, int] = dict(self.screen)

        self.input_ctrl = InputController()
        self.input_lock = asyncio.Lock()
        self._last_win_refresh = 0.0
        self._state_dirty = False

    def request_state_broadcast(self) -> None:
        self._state_dirty = True

    def get_join_url(self) -> str:
        if self.public_url:
            base = self.public_url.rstrip("/")
        else:
            base = f"http://{self.lan_ip}:{self.port}"
        if self.pin:
            return f"{base}/join?pin={self.pin}"
        return f"{base}/join"

    def refresh_windows(self) -> List[Dict[str, Any]]:
        self.screen = get_screen_geometry()
        self.windows = list_open_windows()
        if self.target_window_id and not any(w["id"] == self.target_window_id for w in self.windows):
            if self.windows:
                self.target_window_id = self.windows[0]["id"]
            else:
                self.target_window_id = None
                self.scope = "full"
        elif not self.target_window_id and self.windows:
            self.target_window_id = self.windows[0]["id"]
        self._recompute_bounds()
        return self.windows

    def get_target_window(self) -> Optional[Dict[str, Any]]:
        if not self.target_window_id:
            return None
        for w in self.windows:
            if w["id"] == self.target_window_id:
                return w
        return None

    def _recompute_bounds(self) -> None:
        if self.scope == "window":
            w = self.get_target_window()
            if w:
                self.current_bounds = {
                    "x": int(w["x"]),
                    "y": int(w["y"]),
                    "width": int(w["width"]),
                    "height": int(w["height"]),
                }
                return
        self.current_bounds = dict(self.screen)

    def add_event(self, text: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.events.append(f"[{stamp}] {text}")
        if len(self.events) > 30:
            self.events = self.events[-30:]

    def snapshot(self) -> Dict[str, Any]:
        self._recompute_bounds()
        return {
            "join_url": self.get_join_url(),
            "lan_ip": self.lan_ip,
            "port": self.port,
            "public_url": self.public_url,
            "tunnel_status": self.tunnel_status,
            "has_pin": bool(self.pin),
            "pin": self.pin,
            "fps": self.fps,
            "screen": self.screen,
            "bounds": self.current_bounds,
            "scope": self.scope,
            "target_window_id": self.target_window_id,
            "target_window": self.get_target_window(),
            "windows": self.windows,
            "freeze_touch": self.freeze_touch,
            "users": list(self.clients.values()),
            "events": self.events[-12:],
        }

    def prune_expired(self) -> bool:
        now = time.time()
        changed = False
        # Expire stale laser dots after 3s idle
        stale_lasers = [uid for uid, l in self.lasers.items() if not l.get("active") and (now - l.get("updated_at", 0)) > 2.5]
        for uid in stale_lasers:
            del self.lasers[uid]
            changed = True
        # Expire temporary strokes after 4.5s
        new_strokes = [s for s in self.strokes if s.get("persist") or (now - s.get("created_at", 0)) <= 4.5]
        if len(new_strokes) != len(self.strokes):
            self.strokes = new_strokes
            changed = True
        # Expire touch ripples after 0.7s
        self.ripples = [r for r in self.ripples if (now - r.get("created_at", 0)) <= 0.7]
        return changed


def create_app(state: Optional[RoomState] = None) -> FastAPI:
    room = state or RoomState(
        port=int(os.environ.get("AIRPOINTER_PORT", "8765")),
        pin=os.environ.get("AIRPOINTER_PIN", ""),
        public_url=os.environ.get("AIRPOINTER_PUBLIC_URL", ""),
    )

    async def broadcast_json(targets: List[WebSocket], payload: Dict[str, Any]) -> None:
        if not targets:
            return
        msg = json.dumps(payload, ensure_ascii=False)
        dead: List[WebSocket] = []
        for ws in list(targets):
            try:
                await ws.send_text(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            room.host_sockets.discard(ws)
            room.overlay_sockets.discard(ws)
            dead_cids = [cid for cid, cws in room.client_sockets.items() if cws is ws]
            for cid in dead_cids:
                room.client_sockets.pop(cid, None)
                room.clients.pop(cid, None)
                room.lasers.pop(cid, None)

    async def broadcast_state() -> None:
        snap = room.snapshot()
        # Hide pin from regular phone clients
        client_snap = {k: v for k, v in snap.items() if k != "pin"}
        await broadcast_json(list(room.client_sockets.values()), {"type": "state", "state": client_snap})
        await broadcast_json(list(room.host_sockets), {"type": "state", "state": snap})
        await broadcast_json(
            list(room.overlay_sockets),
            {
                "type": "overlay_state",
                "screen": room.screen,
                "bounds": room.current_bounds,
                "scope": room.scope,
                "target_window": room.get_target_window(),
                "lasers": list(room.lasers.values()),
                "strokes": room.strokes,
                "ripples": room.ripples,
            },
        )

    async def broadcast_overlay_tick() -> None:
        if not room.overlay_sockets:
            return
        await broadcast_json(
            list(room.overlay_sockets),
            {
                "type": "overlay_state",
                "screen": room.screen,
                "bounds": room.current_bounds,
                "scope": room.scope,
                "target_window": room.get_target_window(),
                "lasers": list(room.lasers.values()),
                "strokes": room.strokes,
                "ripples": room.ripples,
            },
        )

    async def screen_stream_loop() -> None:
        while True:
            try:
                interval = 1.0 / float(room.fps)
                if room.client_sockets:
                    now = time.time()
                    if room.scope == "window" and (now - room._last_win_refresh) > 2.0:
                        room._last_win_refresh = now
                        await asyncio.to_thread(room.refresh_windows)

                    room._recompute_bounds()
                    region = room.current_bounds if room.scope == "window" else None
                    note = f"Connected phones: {len(room.client_sockets)} | Scope: {room.scope} | Strokes: {len(room.strokes)}"
                    jpeg_bytes, actual_bounds = await asyncio.to_thread(
                        capture_jpeg,
                        region,
                        60,
                        1280,
                        note,
                    )
                    room.current_bounds = actual_bounds
                    dead_ids: List[str] = []
                    for cid, ws in list(room.client_sockets.items()):
                        try:
                            await ws.send_bytes(jpeg_bytes)
                        except Exception:
                            dead_ids.append(cid)
                    for cid in dead_ids:
                        room.client_sockets.pop(cid, None)
                        room.clients.pop(cid, None)
                        room.lasers.pop(cid, None)
                else:
                    await asyncio.sleep(0.3)
                    continue

                if room.prune_expired():
                    await broadcast_overlay_tick()
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(0.5)

    async def overlay_loop() -> None:
        while True:
            try:
                room.prune_expired()
                if room._state_dirty:
                    room._state_dirty = False
                    await broadcast_state()
                if room.overlay_sockets:
                    await broadcast_overlay_tick()
                await asyncio.sleep(0.04)  # 25Hz smooth overlay tick
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(0.2)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await asyncio.to_thread(room.refresh_windows)
        room.add_event("伺服器啟動完成，等待手機掃碼連線")
        t1 = asyncio.create_task(screen_stream_loop())
        t2 = asyncio.create_task(overlay_loop())
        try:
            yield
        finally:
            t1.cancel()
            t2.cancel()
            await asyncio.gather(t1, t2, return_exceptions=True)

    app = FastAPI(title="AirPointer Web", lifespan=lifespan)
    app.state.room = room
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/favicon.ico")
    async def favicon():
        svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="14" fill="#2563eb"/><circle cx="16" cy="16" r="5" fill="#ef4444"/></svg>'
        return Response(content=svg, media_type="image/svg+xml")

    @app.get("/")
    async def root_redirect():
        return RedirectResponse(url="/join")

    @app.get("/join")
    async def join_page():
        return FileResponse(str(STATIC_DIR / "index.html"))

    @app.get("/host")
    async def host_page():
        return FileResponse(str(STATIC_DIR / "host.html"))

    @app.get("/api/info")
    async def api_info(include_pin: bool = Query(False)):
        snap = room.snapshot()
        if not include_pin:
            snap.pop("pin", None)
        return JSONResponse(snap)

    @app.get("/api/qr.png")
    async def api_qr():
        url = room.get_join_url()
        qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return Response(content=buf.getvalue(), media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.get("/api/windows")
    async def api_windows():
        wins = await asyncio.to_thread(room.refresh_windows)
        await broadcast_state()
        return {"windows": wins, "target_window_id": room.target_window_id}

    @app.post("/api/host/config")
    async def api_host_config(patch: HostConfigPatch):
        if patch.scope is not None:
            if patch.scope not in ("full", "window"):
                raise HTTPException(status_code=400, detail="Invalid scope")
            if patch.scope == "window":
                await asyncio.to_thread(room.refresh_windows)
                if not room.windows and not patch.target_window_id:
                    room.scope = "full"
                    room.add_event("目前偵測不到獨立視窗，維持全螢幕模式")
                else:
                    room.scope = "window"
            else:
                room.scope = "full"
            room.add_event(f"切換授權範圍為：{'鎖定特定視窗' if room.scope == 'window' else '整個螢幕畫面'}")

        if patch.target_window_id is not None:
            room.target_window_id = patch.target_window_id
            room._recompute_bounds()
            w = room.get_target_window()
            if w:
                room.add_event(f"設定授權視窗為：{w['title']}")

        if patch.freeze_touch is not None:
            room.freeze_touch = patch.freeze_touch
            room.add_event("已凍結全部手機觸控（僅保留雷射筆）" if room.freeze_touch else "已恢復手機觸控操作")

        if patch.pin is not None:
            room.pin = patch.pin.strip()
            room.add_event("已更新連線 PIN 碼" if room.pin else "已取消連線 PIN 碼")

        if patch.public_url is not None:
            room.public_url = patch.public_url.strip()
            room.add_event("已更新分享連線網址（QR Code 已同步）")

        if patch.fps is not None:
            room.fps = max(2, min(25, patch.fps))

        await broadcast_state()
        return room.snapshot()

    @app.post("/api/host/user/{user_id}")
    async def api_host_user(user_id: str, patch: UserPermissionPatch):
        user = room.clients.get(user_id)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        if patch.can_laser is not None:
            user["can_laser"] = patch.can_laser
            if not patch.can_laser:
                room.lasers.pop(user_id, None)
            room.add_event(f"{'開啟' if patch.can_laser else '關閉'} {user['name']} 的雷射筆權限")
        if patch.can_touch is not None:
            user["can_touch"] = patch.can_touch
            room.add_event(f"{'開啟' if patch.can_touch else '關閉'} {user['name']} 的觸控電腦權限")
        if patch.kick:
            ws = room.client_sockets.pop(user_id, None)
            room.clients.pop(user_id, None)
            room.lasers.pop(user_id, None)
            room.add_event(f"已移除連線裝置：{user['name']}")
            if ws:
                try:
                    await ws.close(code=4001, reason="Removed by host")
                except Exception:
                    pass
        await broadcast_state()
        return {"ok": True}

    @app.post("/api/host/clear")
    async def api_host_clear():
        room.strokes.clear()
        room.add_event("已清除所有人的螢幕圈選筆記")
        await broadcast_json(list(room.client_sockets.values()), {"type": "strokes_sync", "strokes": []})
        await broadcast_state()
        return {"ok": True}

    def map_norm_to_global(nx: float, ny: float) -> Optional[tuple[int, int]]:
        nx = max(0.0, min(1.0, float(nx)))
        ny = max(0.0, min(1.0, float(ny)))
        b = room.current_bounds
        gx = int(round(b["x"] + nx * b["width"]))
        gy = int(round(b["y"] + ny * b["height"]))
        if room.scope == "window":
            w = room.get_target_window()
            if w:
                if gx < w["x"] or gx > w["x"] + w["width"] or gy < w["y"] or gy > w["y"] + w["height"]:
                    return None
        return gx, gy

    def check_touch_allowed(user: Dict[str, Any]) -> Optional[str]:
        if room.freeze_touch:
            return "主持人已凍結全部觸控（目前僅可用雷射筆）"
        if not user.get("can_touch", False):
            return "主持人尚未開啟你的觸控權限（僅可用雷射筆）"
        now = time.time()
        if room.drag_lock and room.drag_lock["user_id"] != user["id"] and room.drag_lock["until"] > now:
            holder = room.clients.get(room.drag_lock["user_id"], {}).get("name", "其他使用者")
            return f"{holder} 正在拖曳操作中，請稍候"
        return None

    @app.websocket("/ws/host")
    async def ws_host(ws: WebSocket):
        await ws.accept()
        room.host_sockets.add(ws)
        try:
            await ws.send_text(json.dumps({"type": "state", "state": room.snapshot()}, ensure_ascii=False))
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            room.host_sockets.discard(ws)

    @app.websocket("/ws/overlay")
    async def ws_overlay(ws: WebSocket):
        await ws.accept()
        room.overlay_sockets.add(ws)
        try:
            await broadcast_overlay_tick()
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            room.overlay_sockets.discard(ws)

    @app.websocket("/ws/client")
    async def ws_client(
        ws: WebSocket,
        name: str = Query("手機訪客"),
        color: str = Query("#ef4444"),
        pin: str = Query(""),
    ):
        if room.pin and pin.strip() != room.pin:
            await ws.accept()
            await ws.send_text(json.dumps({"type": "auth_error", "message": "PIN 碼錯誤，請重新輸入"}, ensure_ascii=False))
            await ws.close(code=4003)
            return

        await ws.accept()
        user_id = str(uuid.uuid4())[:8]
        clean_name = (name.strip() or "手機訪客")[:16]
        clean_color = color if color.startswith("#") and len(color) in (4, 7) else "#ef4444"
        user = {
            "id": user_id,
            "name": clean_name,
            "color": clean_color,
            "can_laser": True,
            "can_touch": True,
            "joined_at": time.time(),
        }
        room.clients[user_id] = user
        room.client_sockets[user_id] = ws
        room.add_event(f"{clean_name} 已加入協作")

        snap = room.snapshot()
        snap.pop("pin", None)
        await ws.send_text(
            json.dumps(
                {
                    "type": "init",
                    "user": user,
                    "state": snap,
                    "strokes": room.strokes,
                    "lasers": list(room.lasers.values()),
                },
                ensure_ascii=False,
            )
        )
        await broadcast_state()

        try:
            while True:
                raw = await ws.receive_text()
                msg = json.loads(raw)
                mtype = msg.get("type")

                if mtype == "laser":
                    if not user["can_laser"]:
                        continue
                    coords = map_norm_to_global(msg.get("nx", 0.5), msg.get("ny", 0.5))
                    if not coords:
                        continue
                    gx, gy = coords
                    room.lasers[user_id] = {
                        "user_id": user_id,
                        "name": user["name"],
                        "color": user["color"],
                        "gx": gx,
                        "gy": gy,
                        "active": bool(msg.get("active", True)),
                        "updated_at": time.time(),
                    }
                    await broadcast_json(
                        [s for cid, s in room.client_sockets.items() if cid != user_id],
                        {"type": "lasers", "lasers": list(room.lasers.values())},
                    )

                elif mtype == "stroke_start":
                    if not user["can_laser"]:
                        continue
                    coords = map_norm_to_global(msg.get("nx", 0.5), msg.get("ny", 0.5))
                    if not coords:
                        continue
                    stroke = {
                        "id": str(msg.get("id") or uuid.uuid4().hex[:10]),
                        "user_id": user_id,
                        "color": str(msg.get("color") or user["color"]),
                        "width": float(msg.get("width", 4)),
                        "points": [{"gx": coords[0], "gy": coords[1]}],
                        "created_at": time.time(),
                        "persist": bool(msg.get("persist", False)),
                    }
                    room.strokes.append(stroke)
                    if len(room.strokes) > 200:
                        room.strokes = room.strokes[-200:]
                    await broadcast_json(
                        [s for cid, s in room.client_sockets.items() if cid != user_id],
                        {"type": "stroke_add", "stroke": stroke},
                    )

                elif mtype == "stroke_point":
                    if not user["can_laser"]:
                        continue
                    sid = msg.get("id")
                    coords = map_norm_to_global(msg.get("nx", 0.5), msg.get("ny", 0.5))
                    if not coords or not sid:
                        continue
                    for s in reversed(room.strokes):
                        if s["id"] == sid and s["user_id"] == user_id:
                            s["points"].append({"gx": coords[0], "gy": coords[1]})
                            s["created_at"] = time.time()
                            break
                    await broadcast_json(
                        [s for cid, s in room.client_sockets.items() if cid != user_id],
                        {"type": "stroke_point", "id": sid, "gx": coords[0], "gy": coords[1]},
                    )

                elif mtype == "stroke_undo":
                    for i in range(len(room.strokes) - 1, -1, -1):
                        if room.strokes[i]["user_id"] == user_id:
                            room.strokes.pop(i)
                            break
                    await broadcast_json(list(room.client_sockets.values()), {"type": "strokes_sync", "strokes": room.strokes})

                elif mtype == "stroke_clear_mine":
                    room.strokes = [s for s in room.strokes if s["user_id"] != user_id]
                    await broadcast_json(list(room.client_sockets.values()), {"type": "strokes_sync", "strokes": room.strokes})

                elif mtype == "tap":
                    deny = check_touch_allowed(user)
                    if deny:
                        await ws.send_text(json.dumps({"type": "notice", "level": "warn", "message": deny}, ensure_ascii=False))
                        continue
                    coords = map_norm_to_global(msg.get("nx", 0.5), msg.get("ny", 0.5))
                    if not coords:
                        await ws.send_text(json.dumps({"type": "notice", "level": "warn", "message": "安全鎖定：無法點擊授權視窗外"}, ensure_ascii=False))
                        continue
                    gx, gy = coords
                    async with room.input_lock:
                        await asyncio.to_thread(room.input_ctrl.click, gx, gy)
                    ripple = {"id": uuid.uuid4().hex[:6], "gx": gx, "gy": gy, "color": user["color"], "label": user["name"], "created_at": time.time()}
                    room.ripples.append(ripple)
                    room.add_event(f"{user['name']} 點擊電腦座標 ({gx}, {gy})")
                    await broadcast_json(list(room.client_sockets.values()), {"type": "ripple", "ripple": ripple})
                    await broadcast_json(list(room.host_sockets), {"type": "state", "state": room.snapshot()})

                elif mtype == "drag_start":
                    deny = check_touch_allowed(user)
                    if deny:
                        await ws.send_text(json.dumps({"type": "notice", "level": "warn", "message": deny}, ensure_ascii=False))
                        continue
                    coords = map_norm_to_global(msg.get("nx", 0.5), msg.get("ny", 0.5))
                    if not coords:
                        continue
                    room.drag_lock = {"user_id": user_id, "until": time.time() + 2.5}
                    async with room.input_lock:
                        await asyncio.to_thread(room.input_ctrl.mouse_down, coords[0], coords[1])

                elif mtype == "drag_move":
                    if not room.drag_lock or room.drag_lock["user_id"] != user_id:
                        continue
                    coords = map_norm_to_global(msg.get("nx", 0.5), msg.get("ny", 0.5))
                    if not coords:
                        continue
                    room.drag_lock["until"] = time.time() + 2.0
                    async with room.input_lock:
                        await asyncio.to_thread(room.input_ctrl.move_to, coords[0], coords[1])

                elif mtype == "drag_end":
                    if room.drag_lock and room.drag_lock["user_id"] == user_id:
                        room.drag_lock = None
                        async with room.input_lock:
                            coords = map_norm_to_global(msg.get("nx", 0.5), msg.get("ny", 0.5))
                            if coords:
                                await asyncio.to_thread(room.input_ctrl.mouse_up, coords[0], coords[1])

                elif mtype == "scroll":
                    deny = check_touch_allowed(user)
                    if deny:
                        continue
                    coords = map_norm_to_global(msg.get("nx", 0.5), msg.get("ny", 0.5))
                    if not coords:
                        continue
                    dy = int(msg.get("dy", 0))
                    async with room.input_lock:
                        await asyncio.to_thread(room.input_ctrl.scroll, coords[0], coords[1], dy)

                elif mtype == "key":
                    deny = check_touch_allowed(user)
                    if deny:
                        await ws.send_text(json.dumps({"type": "notice", "level": "warn", "message": deny}, ensure_ascii=False))
                        continue
                    key_name = str(msg.get("key", ""))
                    async with room.input_lock:
                        await asyncio.to_thread(room.input_ctrl.send_key, key_name)
                    room.add_event(f"{user['name']} 傳送按鍵 [{key_name}]")
                    await broadcast_json(list(room.host_sockets), {"type": "state", "state": room.snapshot()})

                elif mtype == "text":
                    deny = check_touch_allowed(user)
                    if deny:
                        await ws.send_text(json.dumps({"type": "notice", "level": "warn", "message": deny}, ensure_ascii=False))
                        continue
                    txt = str(msg.get("text", ""))[:500]
                    if txt:
                        async with room.input_lock:
                            await asyncio.to_thread(room.input_ctrl.type_text, txt)
                        room.add_event(f"{user['name']} 輸入文字：{txt[:24]}")
                        await broadcast_json(list(room.host_sockets), {"type": "state", "state": room.snapshot()})

        except WebSocketDisconnect:
            pass
        finally:
            room.client_sockets.pop(user_id, None)
            room.clients.pop(user_id, None)
            room.lasers.pop(user_id, None)
            if room.drag_lock and room.drag_lock["user_id"] == user_id:
                room.drag_lock = None
            room.add_event(f"{clean_name} 已離線")
            await broadcast_state()

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="AirPointer Host Server")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--pin", type=str, default="", help="Optional PIN code for joining phones")
    parser.add_argument("--public-url", type=str, default="", help="Optional tunnel URL for external access")
    parser.add_argument("--fps", type=int, default=12, help="Screen stream frame rate (default: 12)")
    parser.add_argument("--no-overlay", action="store_true", help="Do not auto-launch PySide6 transparent overlay")
    args = parser.parse_args()

    room = RoomState(port=args.port, pin=args.pin, public_url=args.public_url, fps=args.fps)
    app = create_app(room)

    print("\n" + "=" * 56)
    print(" AirPointer 伺服器已啟動！")
    print(f" 電腦端控制台 : http://127.0.0.1:{args.port}/host")
    print(f" 手機端連線網址: {room.get_join_url()}")
    print(" 提示：手機與電腦連同一 Wi-Fi，用手機「相機」掃描 /host 頁面的 QR Code 即可使用")
    print("=" * 56 + "\n")

    overlay_proc = None
    if not args.no_overlay and has_gui_display():
        overlay_path = BASE_DIR / "overlay.py"
        if overlay_path.exists():
            try:
                overlay_proc = subprocess.Popen(
                    [sys.executable, str(overlay_path), "--port", str(args.port)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                overlay_proc = None

    try:
        uvicorn.run(app, host="0.0.0.0", port=args.port, log_level="warning")
    finally:
        if overlay_proc is not None:
            overlay_proc.terminate()


if __name__ == "__main__":
    main()
