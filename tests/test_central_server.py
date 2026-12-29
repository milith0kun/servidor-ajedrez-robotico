"""Suite de pruebas unitarias e integración para el Servidor Central de Ajedrez Robótico."""
from __future__ import annotations

import json
import math
from typing import Any

import chess
import httpx
import pytest
from fastapi.testclient import TestClient

from adapters.arm_esp32_tcp import format_protocolo_brazo
from adapters.arm_flutter_http import FlutterHttpArmAdapter
from config import AppConfig, ArmConfigEntry, GameSettings, SpectatorSettings
from core.protocol import ChessMoveSpec
from core.spectator_bridge import SpectatorBridge
from kinematics.fk_ik_service import KinematicsHub
from main import create_app


# ==============================================================================
#  1. Cinemática FK / IK y Mapa de Alcance
# ==============================================================================

def test_fk_ik_roundtrip_planar():
    hub = KinematicsHub()
    # Pose alcanzable típica apuntando hacia el frente del brazo planar (r > 0)
    seed_angles = [95.0, 110.0, 45.0, 45.0, 90.0, 70.0]
    fk = hub.forward("blancas", seed_angles)
    ik = hub.inverse(
        "blancas",
        fk.x_cm,
        fk.y_cm,
        fk.z_cm,
        phi_deg=fk.phi_deg,
        adjust_phi=False,
        seed=seed_angles,
    )
    assert ik.ok, f"IK planar falló: {ik.note}"
    assert ik.angles is not None
    assert ik.pos_error_cm is not None and ik.pos_error_cm < 0.05

    fk2 = hub.forward("blancas", ik.angles)
    assert math.dist((fk.x_cm, fk.y_cm, fk.z_cm), (fk2.x_cm, fk2.y_cm, fk2.z_cm)) < 0.05


def test_fk_ik_roundtrip_dh_6dof():
    hub = KinematicsHub()
    # Pose alcanzable para D-H 6-DOF
    seed_angles = [170.0, 115.0, 65.0, 180.0, 80.0, 90.0]
    fk = hub.forward("negras", seed_angles)
    ik = hub.inverse(
        "negras",
        fk.x_cm,
        fk.y_cm,
        fk.z_cm,
        phi_deg=fk.phi_deg,
        seed=seed_angles,
    )
    assert ik.ok, f"IK D-H 6-DOF falló: {ik.note}"
    assert ik.angles is not None
    assert ik.pos_error_cm is not None and ik.pos_error_cm < 0.5

    fk2 = hub.forward("negras", ik.angles)
    assert math.dist((fk.x_cm, fk.y_cm, fk.z_cm), (fk2.x_cm, fk2.y_cm, fk2.z_cm)) < 0.5


def test_workspace_reachability_maps():
    hub = KinematicsHub()
    for color in ("blancas", "negras"):
        wmap = hub.workspace_map(color)
        assert wmap["total"] == 64
        assert len(wmap["squares"]) == 64
        assert wmap["reachable_count"] > 0
        for sq, info in wmap["squares"].items():
            assert len(sq) == 2
            assert isinstance(info["reachable"], bool)
            assert "x_cm" in info and "y_cm" in info and "z_cm" in info


# ==============================================================================
#  2. Formateador PROTOCOLO_BRAZO v1.1
# ==============================================================================

def test_format_protocolo_brazo_all_move_types():
    normal = ChessMoveSpec(
        uci="e2e4", san="e4", color="blancas", from_sq="e2", to_sq="e4", piece="P"
    )
    assert format_protocolo_brazo(normal) == "JUGADA PE2:E4"

    capture = ChessMoveSpec(
        uci="e4d5",
        san="exd5",
        color="blancas",
        from_sq="e4",
        to_sq="d5",
        piece="P",
        is_capture=True,
        capture_sq="d5",
    )
    assert format_protocolo_brazo(capture) == "JUGADA PD5:CEM,PE4:D5"

    castling_k = ChessMoveSpec(
        uci="e1g1",
        san="O-O",
        color="blancas",
        from_sq="e1",
        to_sq="g1",
        piece="K",
        is_castling=True,
        rook_from="h1",
        rook_to="f1",
    )
    assert format_protocolo_brazo(castling_k) == "JUGADA RE1:G1,TH1:F1"

    en_passant = ChessMoveSpec(
        uci="e5d6",
        san="exd6",
        color="blancas",
        from_sq="e5",
        to_sq="d6",
        piece="P",
        is_capture=True,
        is_en_passant=True,
        capture_sq="d5",
    )
    assert format_protocolo_brazo(en_passant) == "JUGADA PD5:CEM,PE5:D6"

    promotion = ChessMoveSpec(
        uci="a7a8q",
        san="a8=Q",
        color="blancas",
        from_sq="a7",
        to_sq="a8",
        piece="P",
        is_promotion=True,
        promotion_piece="q",
    )
    assert format_protocolo_brazo(promotion) == "JUGADA PA7:A8=DAMA,PA8:CEM"

    promo_cap = ChessMoveSpec(
        uci="b7a8n",
        san="bxa8=N",
        color="blancas",
        from_sq="b7",
        to_sq="a8",
        piece="P",
        is_capture=True,
        capture_sq="a8",
        is_promotion=True,
        promotion_piece="n",
    )
    assert format_protocolo_brazo(promo_cap) == "JUGADA PA8:CEM,PB7:A8=CABALLO,PA8:CEM"


# ==============================================================================
#  3. FlutterHttpArmAdapter — Descomposición de jugadas especiales (HTTP mock)
# ==============================================================================

@pytest.mark.asyncio
async def test_flutter_http_adapter_special_move_decomposition():
    recorded_calls: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded_calls.append((request.method, path, body))
        if path == "/tablero":
            return httpx.Response(200, json={"descarte": {"x": 18.0, "y": 18.0}})
        if path == "/jugada":
            return httpx.Response(200, json={"ok": True})
        if path == "/estado":
            return httpx.Response(
                200,
                json={"conectado": True, "listo": True, "moviendo": False, "emergencia": False},
            )
        return httpx.Response(404, json={"error": "not found"})

    transport = httpx.MockTransport(handler)
    cfg = ArmConfigEntry(
        name="Brazo Flutter Test",
        adapter="flutter_http",
        base_url="http://flutter.local:8080",
        token="TEST_TOKEN",
        promo_source=[12.0, -15.0],
    )
    hub = KinematicsHub()
    adapter = FlutterHttpArmAdapter("blancas", cfg, hub)

    def _mock_client(timeout_s=None):
        return httpx.AsyncClient(
            base_url=adapter._base_url,
            headers=adapter._headers,
            transport=transport,
        )

    adapter._client = _mock_client  # type: ignore[method-assign]

    # 3a. Enroque: 2 llamadas /jugada (Rey retirar=False, Torre retirar=True)
    recorded_calls.clear()
    castling = ChessMoveSpec(
        uci="e1g1",
        san="O-O",
        color="blancas",
        from_sq="e1",
        to_sq="g1",
        piece="K",
        is_castling=True,
        rook_from="h1",
        rook_to="f1",
    )
    res = await adapter.execute_move(castling)
    assert res.ok and res.steps_executed == 2
    jugadas = [b for m, p, b in recorded_calls if p == "/jugada"]
    assert len(jugadas) == 2
    assert jugadas[0]["desde"] == "e1" and jugadas[0]["hasta"] == "g1" and jugadas[0]["retirar"] is False
    assert jugadas[1]["desde"] == "h1" and jugadas[1]["hasta"] == "f1" and jugadas[1]["retirar"] is True

    # 3b. Captura al paso: retira peón enemigo a descarte + mueve peón propio
    recorded_calls.clear()
    ep = ChessMoveSpec(
        uci="e5d6",
        san="exd6",
        color="blancas",
        from_sq="e5",
        to_sq="d6",
        piece="P",
        is_capture=True,
        is_en_passant=True,
        capture_sq="d5",
    )
    res = await adapter.execute_move(ep)
    assert res.ok and res.steps_executed == 2
    jugadas = [b for m, p, b in recorded_calls if p == "/jugada"]
    assert len(jugadas) == 2
    assert jugadas[0]["desde"] == "d5" and jugadas[0]["hasta"]["sistema"] == "brazo"
    assert jugadas[1]["desde"] == "e5" and jugadas[1]["hasta"] == "d6" and jugadas[1]["retirar"] is True

    # 3c. Promoción con captura y promo_source calibrado: 3 llamadas /jugada
    recorded_calls.clear()
    promo = ChessMoveSpec(
        uci="b7a8q",
        san="bxa8=Q",
        color="blancas",
        from_sq="b7",
        to_sq="a8",
        piece="P",
        is_capture=True,
        capture_sq="a8",
        is_promotion=True,
        promotion_piece="q",
        promo_world_pos=[12.0, -15.0],
    )
    res = await adapter.execute_move(promo)
    assert res.ok and res.steps_executed == 3
    jugadas = [b for m, p, b in recorded_calls if p == "/jugada"]
    assert len(jugadas) == 3
    assert jugadas[0]["desde"] == "a8"  # retira pieza rival capturada
    assert jugadas[1]["desde"] == "b7"  # retira peón promovido
    assert jugadas[2]["desde"]["sistema"] == "tablero" and jugadas[2]["hasta"] == "a8"


# ==============================================================================
#  4. Puente UDP Espectador v1
# ==============================================================================

def test_spectator_bridge_v1_schema():
    bridge = SpectatorBridge(SpectatorSettings(enabled=False, host="127.0.0.1", port=45454))
    board = chess.Board()
    board.push_san("Nf3")
    payload = bridge.emit_from_board(
        board,
        id_partida="P1",
        pc="blancas",
        tipo="LEGAL",
        san="Nf3",
        eval_cp=31,
        mejor="e7e5",
        detalle="Jugada legal",
    )
    required_keys = {
        "version",
        "id_partida",
        "pc",
        "tipo",
        "san",
        "fen",
        "estado",
        "resultado",
        "eval_cp",
        "mejor",
        "ts",
        "detalle",
    }
    assert required_keys.issubset(payload.keys())
    assert payload["version"] == 1
    assert payload["pc"] == "blancas"
    assert payload["tipo"] == "LEGAL"
    assert payload["san"] == "Nf3"
    assert payload["estado"] == "EN_JUEGO"
    assert payload["resultado"] == "*"
    assert payload["fen"] == board.fen()


# ==============================================================================
#  5. Integración completa: ChessOrchestrator + FastAPI TestClient + WebSockets
# ==============================================================================

def _make_test_app():
    cfg = AppConfig(
        game=GameSettings(
            id_partida="P1",
            board_mode="shared_board",
            game_mode="robot_vs_robot",
            verify_after_arm_move=True,
            verify_timeout_s=10.0,
            stockfish_path=None,
        ),
        spectator=SpectatorSettings(enabled=False, host="127.0.0.1", port=45454),
    )
    app = create_app(cfg, enable_tcp_bridge=False)
    # Acelerar mock adapters para tests rápidos
    for arm in app.state.orchestrator.arms.values():
        arm.step_delay_s = 0.01  # type: ignore[attr-defined]
    return app


def test_full_orchestrator_rest_and_websocket_flow():
    app = _make_test_app()
    with TestClient(app) as client:
        # Dashboard offline accesible en GET /
        r_home = client.get("/")
        assert r_home.status_code == 200
        assert "Servidor Central" in r_home.text

        # Estado inicial
        st = client.get("/api/state").json()
        assert st["state"] == "IDLE"
        assert st["id_partida"] == "P1"
        assert st["turn"] == "blancas"

        # Conectar nodo de visión blancas por WebSocket
        with client.websocket_connect("/ws/vision/blancas") as ws_vis:
            init_sync = ws_vis.receive_json()
            assert init_sync["type"] == "sync_fen"
            assert init_sync["fen"] == chess.STARTING_FEN

            # Iniciar partida
            st_start = client.post("/api/game/start").json()
            assert st_start["state"] == "WAIT_VISION"
            m1 = ws_vis.receive_json()
            m2 = ws_vis.receive_json()
            assert {m1["type"], m2["type"]} == {"sync_fen", "trigger_scan"}

            # Jugada manual normal (e2e4) -> pausa visión, mueve brazo, sync_fen, trigger_scan, VERIFY_BOARD
            res_move = client.post(
                "/api/move/manual", json={"uci": "e2e4", "execute_on_arm": True}
            )
            assert res_move.status_code == 200
            body = res_move.json()
            assert body["ok"] is True
            assert body["move"]["san"] == "e4"
            assert body["state"] == "VERIFY_BOARD"

            ws_msgs = [ws_vis.receive_json(), ws_vis.receive_json(), ws_vis.receive_json()]
            assert ws_msgs[0]["type"] == "pause_vision"
            assert ws_msgs[1]["type"] == "sync_fen"
            assert ws_msgs[1]["last_uci"] == "e2e4"
            assert ws_msgs[2]["type"] == "trigger_scan"

            # Enviar verificación de visión con la FEN esperada -> pasa a WAIT_VISION
            ws_vis.send_json(
                {
                    "type": "board_observation",
                    "side": "blancas",
                    "fen": body["fen"],
                    "camera_ok": True,
                    "aruco_ok": True,
                    "fps": 18.5,
                }
            )
            ack = ws_vis.receive_json()
            assert ack["type"] == "ack"
            assert ack["ok"] is True
            assert ack["action"] == "verified"
            assert ack["state"] == "WAIT_VISION"

            # Desactivar verificación automática para encadenar captura y enroque rápidamente
            client.post("/api/game/mode", json={"verify_after_arm_move": False})

            # Secuencia que incluye captura (exd5) y enroque blanco (O-O)
            for uci in ["d7d5", "e4d5", "g8f6", "g1f3", "b8c6", "f1e2", "e7e6"]:
                r = client.post("/api/move/manual", json={"uci": uci, "execute_on_arm": True})
                assert r.status_code == 200
                data = r.json()
                assert data["ok"] is True
                if uci == "e4d5":
                    assert data["move"]["is_capture"] is True
                    assert data["move"]["capture_sq"] == "d5"

            # Enroque corto blanco e1g1
            r_castle = client.post(
                "/api/move/manual", json={"uci": "e1g1", "execute_on_arm": True}
            )
            assert r_castle.status_code == 200
            c_data = r_castle.json()
            assert c_data["ok"] is True
            assert c_data["move"]["is_castling"] is True
            assert c_data["move"]["rook_from"] == "h1"
            assert c_data["move"]["rook_to"] == "f1"
            assert c_data["move"]["san"] == "O-O"

        # Paso autónomo de motor (step-engine) para negras
        r_step = client.post("/api/game/step-engine")
        assert r_step.status_code == 200
        step_data = r_step.json()
        assert step_data["ok"] is True
        assert step_data["move"]["color"] == "negras"

        # E-STOP global detiene ambos brazos y bloquea nuevas jugadas
        r_estop = client.post("/api/estop")
        assert r_estop.status_code == 200
        estop_snap = r_estop.json()
        assert estop_snap["state"] == "EMERGENCY_HALT"
        assert estop_snap["arms"]["blancas"]["emergency"] is True
        assert estop_snap["arms"]["negras"]["emergency"] is True

        r_blocked = client.post("/api/move/manual", json={"uci": "d2d4", "execute_on_arm": True})
        assert r_blocked.status_code == 409

        # Rearmar E-STOP vuelve a IDLE
        r_clear = client.post("/api/estop/clear")
        assert r_clear.status_code == 200
        clear_snap = r_clear.json()
        assert clear_snap["state"] == "IDLE"
        assert clear_snap["arms"]["blancas"]["emergency"] is False
        assert clear_snap["arms"]["negras"]["emergency"] is False

        # Endpoints de cinemática FK / IK / IK-square / Workspace
        r_fk = client.post(
            "/api/kinematics/fk", json={"color": "blancas", "angles": [90, 90, 90, 90, 90, 90]}
        )
        assert r_fk.status_code == 200
        fk_body = r_fk.json()
        assert "x_cm" in fk_body and "y_cm" in fk_body and "z_cm" in fk_body

        r_ik = client.post(
            "/api/kinematics/ik",
            json={"color": "blancas", "x_cm": 17.0, "y_cm": 10.5, "z_cm": 3.0, "phi_deg": -90.0},
        )
        assert r_ik.status_code == 200
        assert r_ik.json()["ok"] is True

        r_ik_sq = client.post(
            "/api/kinematics/ik-square", json={"color": "blancas", "square": "d3"}
        )
        assert r_ik_sq.status_code == 200
        assert r_ik_sq.json()["square"] == "d3"
        assert r_ik_sq.json()["ok"] is True

        r_ws = client.get("/api/kinematics/workspace/blancas")
        assert r_ws.status_code == 200
        assert r_ws.json()["total"] == 64

        # Reset incrementa id_partida y restaura FEN inicial
        r_reset = client.post("/api/game/reset")
        assert r_reset.status_code == 200
        reset_snap = r_reset.json()
        assert reset_snap["id_partida"] == "P2"
        assert reset_snap["fen"] == chess.STARTING_FEN


def test_tcp_vision_bridge_parser_and_http_observation():
    from core.tcp_vision_bridge import parse_jugada_to_uci

    assert parse_jugada_to_uci("JUGADA PE2:E4") == "e2e4"
    assert parse_jugada_to_uci("JUGADA PA4:CEM,PB2:A4") == "b2a4"
    assert parse_jugada_to_uci("JUGADA RE1:G1,TH1:F1") == "e1g1"
    assert parse_jugada_to_uci("JUGADA PD5:CEM,PE5:D6") == "e5d6"
    assert parse_jugada_to_uci("JUGADA PE7:E8=DAMA,PE8:CEM") == "e7e8q"
    assert parse_jugada_to_uci("INVALIDO") is None

    app = _make_test_app()
    with TestClient(app) as client:
        r = client.post(
            "/api/vision/observation",
            json={"type": "heartbeat", "side": "blancas", "camera_ok": True, "aruco_ok": True},
        )
        assert r.status_code == 200
        assert r.json()["action"] == "heartbeat_ack"


def test_strict_verify_blocks_next_arm_and_color_isolation():
    cfg = AppConfig(
        game=GameSettings(
            id_partida="P1",
            board_mode="shared_board",
            game_mode="robot_vs_robot",
            verify_after_arm_move=True,
            strict_verify=True,
            verify_timeout_s=1.0,
            stockfish_path=None,
        ),
        spectator=SpectatorSettings(enabled=False, host="127.0.0.1", port=45454),
    )
    app = create_app(cfg, enable_tcp_bridge=False)
    for arm in app.state.orchestrator.arms.values():
        arm.step_delay_s = 0.01  # type: ignore[attr-defined]

    with TestClient(app) as client:
        with client.websocket_connect("/ws/vision/blancas") as ws_vis:
            _ = ws_vis.receive_json()  # sync_fen inicial
            client.post("/api/game/start")
            _ = ws_vis.receive_json()
            _ = ws_vis.receive_json()

            # Ejecuta e2e4 -> entra en VERIFY_BOARD
            r = client.post("/api/move/manual", json={"uci": "e2e4", "execute_on_arm": True})
            assert r.status_code == 200 and r.json()["state"] == "VERIFY_BOARD"
            for _ in range(3):
                _ = ws_vis.receive_json()

            # Cámara reporta que e2 sigue ocupada (la pieza NO se movió físicamente)
            ws_vis.send_json(
                {
                    "type": "board_observation",
                    "side": "blancas",
                    "fen": chess.STARTING_FEN,
                    "camera_ok": True,
                    "aruco_ok": True,
                }
            )
            ack = ws_vis.receive_json()
            assert ack["ok"] is False and ack["action"] == "verify_mismatch"

            # Esperar timeout estricto (1s) -> revierte jugada y vuelve a IDLE (bloquea al otro brazo)
            import time as _t

            _t.sleep(1.3)
            st = client.get("/api/state").json()
            assert st["state"] == "IDLE"
            assert st["turn"] == "blancas"
            assert len(st["move_history"]) == 0

            # Ahora sí se verifica cuando e2 queda vacía y e4 tiene peón blanco (incluso con d8/e8 intercambiados)
            client.post("/api/game/start")
            r2 = client.post("/api/move/manual", json={"uci": "e2e4", "execute_on_arm": True})
            assert r2.json()["state"] == "VERIFY_BOARD"
            ws_vis.send_json(
                {
                    "type": "board_observation",
                    "side": "blancas",
                    "fen": "rnbkqbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b - - 0 1",
                    "camera_ok": True,
                    "aruco_ok": True,
                }
            )
            # Drena mensajes hasta el ack de verificación
            found_verified = False
            for _ in range(10):
                msg = ws_vis.receive_json()
                if msg.get("type") == "ack" and msg.get("action") == "verified":
                    found_verified = True
                    break
            assert found_verified
            st2 = client.get("/api/state").json()
            assert st2["state"] == "WAIT_VISION" and st2["turn"] == "negras"


def test_vision_driven_only_does_not_autoplay_and_uses_laptop_moves():
    import time as _t

    cfg = AppConfig(
        game=GameSettings(
            id_partida="P1",
            board_mode="shared_board",
            game_mode="robot_vs_robot",
            verify_after_arm_move=True,
            strict_verify=True,
            verify_timeout_s=5.0,
            auto_play_on_start=False,
            vision_driven_only=True,
            stockfish_path=None,
        ),
        spectator=SpectatorSettings(enabled=False, host="127.0.0.1", port=45454),
    )
    app = create_app(cfg, enable_tcp_bridge=False)
    for arm in app.state.orchestrator.arms.values():
        arm.step_delay_s = 0.01  # type: ignore[attr-defined]

    with TestClient(app) as client:
        with (
            client.websocket_connect("/ws/vision/blancas") as ws_w,
            client.websocket_connect("/ws/vision/negras") as ws_b,
        ):
            _ = ws_w.receive_json()
            _ = ws_b.receive_json()

            # Iniciar partida NO debe mover nada por sí solo
            st = client.post("/api/game/start").json()
            assert st["state"] == "WAIT_VISION"
            _t.sleep(0.2)
            assert len(client.get("/api/state").json()["move_history"]) == 0

            # Visión Negras intenta enviar jugada fuera de turno -> ignorada
            ws_b.send_json(
                {
                    "type": "board_observation",
                    "side": "negras",
                    "best_move_uci": "e7e5",
                    "camera_ok": True,
                    "aruco_ok": True,
                }
            )
            _t.sleep(0.15)
            assert len(client.get("/api/state").json()["move_history"]) == 0

            # Visión Blancas envía su jugada e2e4 -> servidor la ejecuta en brazo blancas
            ws_w.send_json(
                {
                    "type": "board_observation",
                    "side": "blancas",
                    "best_move_uci": "e2e4",
                    "camera_ok": True,
                    "aruco_ok": True,
                }
            )
            _t.sleep(0.35)
            st_mid = client.get("/api/state").json()
            assert len(st_mid["move_history"]) == 1
            assert st_mid["move_history"][0]["uci"] == "e2e4"
            assert st_mid["move_history"][0]["source"] == "vision_engine_blancas"
            assert st_mid["state"] == "VERIFY_BOARD"

            # Visión Negras verifica mediante detected_uci que e2e4 ocurrió físicamente
            ws_b.send_json(
                {
                    "type": "board_observation",
                    "side": "negras",
                    "detected_uci": "e2e4",
                    "camera_ok": True,
                    "aruco_ok": True,
                }
            )
            _t.sleep(0.2)
            st_after = client.get("/api/state").json()
            assert st_after["state"] == "WAIT_VISION"
            assert st_after["turn"] == "negras"

            # Ahora Visión Negras envía e7e5 -> servidor la ejecuta en brazo negras
            ws_b.send_json(
                {
                    "type": "board_observation",
                    "side": "negras",
                    "best_move_uci": "e7e5",
                    "camera_ok": True,
                    "aruco_ok": True,
                }
            )
            st_final = {}
            for _ in range(40):
                _t.sleep(0.15)
                st_final = client.get("/api/state").json()
                if len(st_final["move_history"]) >= 2:
                    break
            assert len(st_final["move_history"]) == 2
            assert st_final["move_history"][1]["uci"] == "e7e5"
            assert st_final["move_history"][1]["source"] == "vision_engine_negras"


def test_swap_vision_and_swap_arms():
    app = _make_test_app()
    with TestClient(app) as client:
        st0 = client.get("/api/state").json()
        assert st0["vision_swapped"] is False
        assert st0["arms_swapped"] is False
        cam_w0 = st0["vision"]["blancas"]["esp32_cam_ip"]
        cam_b0 = st0["vision"]["negras"]["esp32_cam_ip"]
        arm_w0 = st0["arms"]["blancas"]["name"]
        arm_b0 = st0["arms"]["negras"]["name"]

        # Swap visión / cámaras
        r_v = client.post("/api/vision/swap")
        assert r_v.status_code == 200
        sv = r_v.json()
        assert sv["vision_swapped"] is True
        assert sv["vision"]["blancas"]["esp32_cam_ip"] == cam_b0
        assert sv["vision"]["negras"]["esp32_cam_ip"] == cam_w0

        # Swap brazos
        r_a = client.post("/api/arms/swap")
        assert r_a.status_code == 200
        sa = r_a.json()
        assert sa["arms_swapped"] is True
        assert sa["arms"]["blancas"]["name"] == arm_b0
        assert sa["arms"]["negras"]["name"] == arm_w0
        # Cinemática acompaña a cada brazo físico
        assert app.state.orchestrator.kinematics.get_profile("blancas").profile_id == "brazo_dh_6dof"
        assert app.state.orchestrator.kinematics.get_profile("negras").profile_id == "brazo_app_planar"
