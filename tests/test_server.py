import io
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from server import RoomState, create_app


SAMPLE_WINDOWS = [
    {"id": "w1", "title": "測試簡報.pdf", "x": 100, "y": 100, "width": 500, "height": 400}
]


def make_test_app(pin: str = ""):
    room = RoomState(port=8765, pin=pin)
    room.windows = list(SAMPLE_WINDOWS)
    room.target_window_id = "w1"
    return create_app(room), room


def test_pages_and_qr_png():
    app, _room = make_test_app()
    with TestClient(app) as client:
        r_join = client.get("/join")
        assert r_join.status_code == 200
        assert "AirPointer" in r_join.text

        r_host = client.get("/host")
        assert r_host.status_code == 200
        assert "/api/qr.png" in r_host.text

        r_qr = client.get("/api/qr.png")
        assert r_qr.status_code == 200
        assert r_qr.headers["content-type"] == "image/png"
        img = Image.open(io.BytesIO(r_qr.content))
        assert img.size[0] > 50 and img.size[1] > 50


def test_pin_auth_and_config_updates():
    app, room = make_test_app(pin="2468")
    with TestClient(app) as client:
        info = client.get("/api/info").json()
        assert info["has_pin"] is True
        assert "pin" not in info
        assert "pin=2468" in info["join_url"]

        # Wrong PIN rejected
        with client.websocket_connect("/ws/client?name=BadUser&pin=0000") as ws:
            msg = ws.receive_json()
            assert msg["type"] == "auth_error"

        # Update public_url
        res = client.post("/api/host/config", json={"public_url": "https://demo.example.com"})
        assert res.status_code == 200
        assert room.get_join_url() == "https://demo.example.com/join?pin=2468"


def test_multi_phone_laser_strokes_and_touch_security():
    app, room = make_test_app()
    with patch("server.list_open_windows", return_value=list(SAMPLE_WINDOWS)), \
         patch.object(room.input_ctrl, "click", return_value=True) as mock_click, \
         patch.object(room.input_ctrl, "mouse_down", return_value=True) as mock_down:
        with TestClient(app) as client:
            with client.websocket_connect("/ws/client?name=Alice&color=%23ef4444") as ws_a, \
                 client.websocket_connect("/ws/client?name=Bob&color=%233b82f6") as ws_b, \
                 client.websocket_connect("/ws/overlay") as ws_ov:

                init_a = ws_a.receive_json()
                assert init_a["type"] == "init"
                alice_id = init_a["user"]["id"]

                init_b = ws_b.receive_json()
                assert init_b["type"] == "init"

                def next_json(ws):
                    while True:
                        msg = ws.receive()
                        if "text" in msg and msg["text"] is not None:
                            import json
                            return json.loads(msg["text"])

                # Alice sends laser -> Bob receives lasers & overlay receives overlay_state
                ws_a.send_json({"type": "laser", "nx": 0.5, "ny": 0.5, "active": True})
                got_laser = False
                for _ in range(6):
                    m = next_json(ws_b)
                    if m.get("type") == "lasers" and any(l["name"] == "Alice" for l in m["lasers"]):
                        got_laser = True
                        break
                assert got_laser

                ov_msg = next_json(ws_ov)
                assert ov_msg["type"] == "overlay_state"

                # Alice draws highlight stroke -> Bob receives stroke_add
                ws_a.send_json({"type": "stroke_start", "id": "s1", "nx": 0.2, "ny": 0.2, "persist": True})
                got_stroke = False
                for _ in range(6):
                    m = next_json(ws_b)
                    if m.get("type") == "stroke_add" and m["stroke"]["id"] == "s1":
                        got_stroke = True
                        break
                assert got_stroke

                # Scope locked to window w1 (x=100..600, y=100..500)
                res = client.post("/api/host/config", json={"scope": "window", "target_window_id": "w1"})
                assert res.status_code == 200
                assert res.json()["scope"] == "window"

                # Alice taps center -> maps strictly inside w1
                ws_a.send_json({"type": "tap", "nx": 0.5, "ny": 0.5})
                got_ripple = False
                for _ in range(6):
                    m = next_json(ws_a)
                    if m.get("type") == "ripple":
                        got_ripple = True
                        break
                assert got_ripple
                mock_click.assert_called()
                cx, cy = mock_click.call_args[0]
                assert 100 <= cx <= 600 and 100 <= cy <= 500

                # Freeze touch -> Alice tap blocked with notice
                client.post("/api/host/config", json={"freeze_touch": True})
                ws_a.send_json({"type": "tap", "nx": 0.5, "ny": 0.5})
                got_notice = False
                for _ in range(6):
                    m = next_json(ws_a)
                    if m.get("type") == "notice":
                        got_notice = True
                        break
                assert got_notice

                # Unfreeze & test drag lock: Alice drags, Bob's tap is blocked while locked
                client.post("/api/host/config", json={"freeze_touch": False})
                ws_a.send_json({"type": "drag_start", "nx": 0.3, "ny": 0.3})
                # Give server event loop a brief turn by sending a second message from Alice
                ws_a.send_json({"type": "drag_move", "nx": 0.4, "ny": 0.4})
                ws_b.send_json({"type": "tap", "nx": 0.5, "ny": 0.5})
                bob_blocked = False
                for _ in range(6):
                    m = next_json(ws_b)
                    if m.get("type") == "notice" and "拖曳" in m.get("message", ""):
                        bob_blocked = True
                        break
                assert bob_blocked
                mock_down.assert_called()

                # Toggle Alice touch off via host API
                res_u = client.post(f"/api/host/user/{alice_id}", json={"can_touch": False})
                assert res_u.status_code == 200


def test_tunnel_regex_and_launcher_port():
    from launcher import find_free_port
    from tunnel_helper import TRYCLOUDFLARE_RE

    sample_log = "2026-12-16T10:00:00Z INF |  https://bright-forest-demo.trycloudflare.com  |"
    m = TRYCLOUDFLARE_RE.search(sample_log)
    assert m is not None
    assert m.group(0) == "https://bright-forest-demo.trycloudflare.com"

    port = find_free_port(8765)
    assert isinstance(port, int) and port >= 8765

