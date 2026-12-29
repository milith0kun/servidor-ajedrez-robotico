"""Aplicación FastAPI del Servidor Central de Ajedrez Robótico (4 Nodos)."""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse

from config import AppConfig, BASE_DIR, load_config
from core.orchestrator import ChessOrchestrator
from core.tcp_vision_bridge import TcpVisionBridge
from core.protocol import (
    ColorSide,
    FKRequest,
    GameModeRequest,
    IKRequest,
    JointMoveRequest,
    ManualMoveRequest,
    SquareIKRequest,
    VisionObservation,
)

WEB_INDEX_PATH = BASE_DIR / "web" / "index.html"


def _validate_color(color: str) -> ColorSide:
    c = color.strip().lower()
    if c not in ("blancas", "negras"):
        raise HTTPException(status_code=400, detail=f"Color inválido: {color!r} (use 'blancas' o 'negras')")
    return c  # type: ignore[return-value]


def create_app(cfg: Optional[AppConfig] = None, enable_tcp_bridge: bool = True) -> FastAPI:
    app_cfg = cfg or load_config()
    orchestrator = ChessOrchestrator(app_cfg)
    tcp_bridge = (
        TcpVisionBridge(orchestrator, host=app_cfg.server.host, port_blancas=5001, port_negras=5002)
        if enable_tcp_bridge
        else None
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await orchestrator.startup()
        if tcp_bridge is not None:
            await tcp_bridge.start()
        try:
            yield
        finally:
            if tcp_bridge is not None:
                await tcp_bridge.stop()
            await orchestrator.shutdown()

    app = FastAPI(
        title="Servidor Central de Ajedrez Robótico",
        description="Hub central de coordinación para 2 sistemas de Visión (entrega_v2) y 2 Brazos Robóticos ESP32.",
        version="1.1.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.config = app_cfg
    app.state.orchestrator = orchestrator
    app.state.tcp_bridge = tcp_bridge

    # ------------------------------------------------------------------
    #  Dashboard estático (100% offline)
    # ------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def index() -> Any:
        if WEB_INDEX_PATH.exists():
            return FileResponse(WEB_INDEX_PATH, media_type="text/html; charset=utf-8")
        return HTMLResponse("<h1>Dashboard no encontrado (web/index.html)</h1>", status_code=404)

    # ------------------------------------------------------------------
    #  Estado y control de partida
    # ------------------------------------------------------------------

    @app.get("/api/state")
    async def get_state() -> dict[str, Any]:
        return await orchestrator.get_snapshot()

    @app.post("/api/game/start")
    async def game_start() -> dict[str, Any]:
        try:
            return await orchestrator.start_game()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/game/reset")
    async def game_reset() -> dict[str, Any]:
        return await orchestrator.reset_game()

    @app.post("/api/game/mode")
    async def game_mode(req: GameModeRequest) -> dict[str, Any]:
        return await orchestrator.update_mode(req)

    @app.post("/api/game/demo-mode")
    async def game_demo_mode(body: dict[str, Any]) -> dict[str, Any]:
        enabled = bool(body.get("enabled", True))
        start_now = bool(body.get("start_now", False))
        try:
            return await orchestrator.set_demo_mode(enabled=enabled, start_now=start_now)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/move/manual")
    async def manual_move(req: ManualMoveRequest) -> dict[str, Any]:
        try:
            return await orchestrator.execute_manual_move(
                req.uci, execute_on_arm=req.execute_on_arm, source="manual"
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/game/step-engine")
    async def step_engine() -> dict[str, Any]:
        try:
            return await orchestrator.trigger_engine_turn(execute_on_arm=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    #  Control directo de brazos y E-STOP Global
    # ------------------------------------------------------------------

    @app.post("/api/arms/swap")
    async def arms_swap() -> dict[str, Any]:
        try:
            return await orchestrator.swap_arms()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/vision/swap")
    async def vision_swap() -> dict[str, Any]:
        return await orchestrator.swap_vision()

    @app.post("/api/arms/{color}/retract")
    async def arm_retract(color: str) -> dict[str, Any]:
        side = _validate_color(color)
        try:
            return await orchestrator.retract_arm(side)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/arms/{color}/stop")
    async def arm_stop(color: str) -> dict[str, Any]:
        side = _validate_color(color)
        return await orchestrator.stop_arm(side)

    @app.post("/api/arms/{color}/enable")
    async def arm_enable(color: str, speed_dps: int = 20) -> dict[str, Any]:
        side = _validate_color(color)
        arm = orchestrator.arms[side]
        if hasattr(arm, "enable_servos"):
            res = await arm.enable_servos(speed_dps=speed_dps)
            await orchestrator.broadcast_dashboard()
            return {"ok": res.ok, "message": res.message}
        raise HTTPException(status_code=501, detail=f"Adaptador {arm.cfg.adapter} no soporta /enable directo")

    @app.post("/api/arms/{color}/disable")
    async def arm_disable(color: str) -> dict[str, Any]:
        side = _validate_color(color)
        arm = orchestrator.arms[side]
        if hasattr(arm, "disable_servos"):
            res = await arm.disable_servos()
            await orchestrator.broadcast_dashboard()
            return {"ok": res.ok, "message": res.message}
        raise HTTPException(status_code=501, detail=f"Adaptador {arm.cfg.adapter} no soporta /disable directo")

    @app.post("/api/arms/{color}/joint")
    async def arm_joint(color: str, req: JointMoveRequest) -> dict[str, Any]:
        side = _validate_color(color)
        arm = orchestrator.arms[side]
        if hasattr(arm, "set_joint"):
            res = await arm.set_joint(req.joint, req.angle, speed_dps=req.speed_dps)
            await orchestrator.broadcast_dashboard()
            return {"ok": res.ok, "message": res.message}
        raise HTTPException(status_code=501, detail=f"Adaptador {arm.cfg.adapter} no soporta /joint directo")

    @app.post("/api/estop")
    async def estop() -> dict[str, Any]:
        return await orchestrator.emergency_stop_all()

    @app.post("/api/estop/clear")
    async def estop_clear() -> dict[str, Any]:
        return await orchestrator.clear_emergency()

    # ------------------------------------------------------------------
    #  Visión por HTTP (oficial y alias compatible)
    # ------------------------------------------------------------------

    @app.post("/api/vision/observation")
    async def vision_observation(obs: VisionObservation) -> dict[str, Any]:
        obs.side = orchestrator.resolve_vision_side(obs.side)
        return await orchestrator.handle_vision_observation(obs)

    @app.post("/api/vision/simulate")
    async def vision_simulate(obs: VisionObservation) -> dict[str, Any]:
        obs.side = orchestrator.resolve_vision_side(obs.side)
        return await orchestrator.handle_vision_observation(obs)

    # ------------------------------------------------------------------
    #  Cinemática directa (FK), inversa (IK) y mapa de alcance
    # ------------------------------------------------------------------

    @app.post("/api/kinematics/fk")
    async def kinematics_fk(req: FKRequest) -> dict[str, Any]:
        res = orchestrator.kinematics.forward(req.color, req.angles)
        return {"color": req.color, **res.to_dict()}

    @app.post("/api/kinematics/ik")
    async def kinematics_ik(req: IKRequest) -> dict[str, Any]:
        res = await asyncio.to_thread(
            orchestrator.kinematics.inverse,
            req.color,
            req.x_cm,
            req.y_cm,
            req.z_cm,
            req.phi_deg,
            req.adjust_phi,
            req.seed_angles,
        )
        return {"color": req.color, **res.to_dict()}

    @app.post("/api/kinematics/ik-square")
    async def kinematics_ik_square(req: SquareIKRequest) -> dict[str, Any]:
        try:
            res = await asyncio.to_thread(
                orchestrator.kinematics.inverse_square,
                req.color,
                req.square,
                req.z_offset_cm,
                req.phi_deg,
            )
            return {"color": req.color, **res}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/kinematics/workspace/{color}")
    async def kinematics_workspace(color: str) -> dict[str, Any]:
        side = _validate_color(color)
        return await asyncio.to_thread(orchestrator.kinematics.workspace_map, side)

    # ------------------------------------------------------------------
    #  Calibración en vivo de tablero y distancias para ambos brazos
    # ------------------------------------------------------------------

    @app.post("/api/calibrate/blancas")
    async def calibrate_blancas(body: dict[str, Any]) -> dict[str, Any]:
        from kinematics.profiles import PlanarArmProfile

        prof = orchestrator.kinematics.get_profile("blancas")
        if not isinstance(prof, PlanarArmProfile):
            raise HTTPException(status_code=400, detail="Perfil de blancas no es planar")
        if "a1" in body and len(body["a1"]) == 2:
            prof.a1 = (float(body["a1"][0]), float(body["a1"][1]))
        if "h1" in body and len(body["h1"]) == 2:
            prof.h1 = (float(body["h1"][0]), float(body["h1"][1]))
        if "a8" in body and len(body["a8"]) == 2:
            prof.a8 = (float(body["a8"][0]), float(body["a8"][1]))
        for fld in ("z_table_cm", "z_grip_cm", "z_clear_cm", "max_phi_dev_deg", "grip_open_deg", "grip_close_deg"):
            if fld in body:
                setattr(prof, fld, float(body[fld]))
        if "signs" in body and len(body["signs"]) == 4:
            prof.signs = [int(v) for v in body["signs"]]
        if "discard_xy" in body and len(body["discard_xy"]) == 2:
            prof.discard_xy = (float(body["discard_xy"][0]), float(body["discard_xy"][1]))
        wm = orchestrator.kinematics.workspace_map("blancas")
        return {
            "ok": True,
            "a1": prof.a1,
            "h1": prof.h1,
            "a8": prof.a8,
            "z_table_cm": prof.z_table_cm,
            "z_grip_cm": prof.z_grip_cm,
            "z_clear_cm": prof.z_clear_cm,
            "signs": prof.signs,
            "reachable_count": wm["reachable_count"],
        }

    @app.post("/api/calibrate/blancas/goto")
    async def calibrate_blancas_goto(body: dict[str, Any]) -> dict[str, Any]:
        """Lleva Brazo Blancas suavemente encima de una casilla (ej. {"square":"e2","z_offset_cm":3.0}) para medir precisión."""
        arm = orchestrator.arms["blancas"]
        if not hasattr(arm, "_send_raw_angles_sequence"):
            raise HTTPException(status_code=400, detail="Brazo Blancas no está en modo esp32_tcp")
        sq = str(body.get("square", "e2"))
        z_off = float(body.get("z_offset_cm", 2.0))
        grip = float(body.get("grip_deg", 70.0))
        ik = orchestrator.kinematics.inverse_square("blancas", sq, z_offset_cm=z_off, seed=arm._angles)
        if not ik["ok"] or not ik["angles"]:
            raise HTTPException(status_code=422, detail=f"IK falló en {sq}: {ik['note']}")
        ang = list(ik["angles"])
        ang[5] = grip
        res = await arm._send_raw_angles_sequence([ang])  # type: ignore[attr-defined]
        return {"ok": res.ok, "square": sq, "target_cm": ik["target_cm"], "angles": ang, "message": res.message}

    @app.post("/api/calibrate/negras")
    async def calibrate_negras(body: dict[str, Any]) -> dict[str, Any]:
        """Envía save_chess_config al ESP32 de Brazo Negras por WebSocket (guarda en NVS)."""
        import json as _json
        import websockets as _ws

        ws_url = app_cfg.arms["negras"].ws_url
        payload = {"type": "save_chess_config", **body}
        try:
            async with _ws.connect(ws_url, open_timeout=4.0) as ws:
                await ws.send(_json.dumps(payload))
                await asyncio.sleep(0.4)
            return {"ok": True, "sent": payload, "ws_url": ws_url}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"No se pudo enviar config a Brazo Negras: {exc}") from exc

    # ------------------------------------------------------------------
    #  Chequeo de red (ESP32-CAM + Brazos)
    # ------------------------------------------------------------------

    @app.get("/api/network/check")
    async def network_check() -> dict[str, Any]:
        async def _ping_camera(side: str, url: str) -> dict[str, Any]:
            t0 = time.perf_counter()
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(1.5, connect=1.0)) as client:
                    r = await client.get(url)
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    return {
                        "side": side,
                        "url": url,
                        "reachable": r.status_code < 400,
                        "status_code": r.status_code,
                        "latency_ms": latency_ms,
                        "bytes": len(r.content),
                        "error": None,
                    }
            except Exception as exc:
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                return {
                    "side": side,
                    "url": url,
                    "reachable": False,
                    "status_code": None,
                    "latency_ms": latency_ms,
                    "bytes": 0,
                    "error": str(exc),
                }

        cam_w_task = _ping_camera("blancas", app_cfg.vision_nodes["blancas"].capture_url)
        cam_b_task = _ping_camera("negras", app_cfg.vision_nodes["negras"].capture_url)
        arm_w_task = (
            orchestrator.arms["blancas"].get_status(force_probe=True)
            if "force_probe" in orchestrator.arms["blancas"].get_status.__code__.co_varnames
            else orchestrator.arms["blancas"].get_status()
        )
        arm_b_task = (
            orchestrator.arms["negras"].get_status(force_probe=True)
            if "force_probe" in orchestrator.arms["negras"].get_status.__code__.co_varnames
            else orchestrator.arms["negras"].get_status()
        )

        cam_w, cam_b, arm_w, arm_b = await asyncio.gather(
            cam_w_task, cam_b_task, arm_w_task, arm_b_task
        )
        return {
            "ts": round(time.time(), 3),
            "cameras": {"blancas": cam_w, "negras": cam_b},
            "arms": {
                "blancas": arm_w.model_dump(),
                "negras": arm_b.model_dump(),
            },
            "spectator": orchestrator.spectator.status_dict(),
        }

    # ------------------------------------------------------------------
    #  WebSockets: Visión y Dashboard
    # ------------------------------------------------------------------

    @app.websocket("/ws/vision/{color}")
    async def ws_vision(ws: WebSocket, color: str) -> None:
        c = color.strip().lower()
        if c not in ("blancas", "negras"):
            await ws.close(code=1008, reason="Color inválido")
            return
        raw_side: ColorSide = c  # type: ignore[assignment]
        await ws.accept()
        await orchestrator.register_vision(raw_side, ws)
        try:
            while True:
                raw = await ws.receive_json()
                if isinstance(raw, dict):
                    effective_side = orchestrator.resolve_vision_side(raw_side)
                    raw["side"] = effective_side
                    try:
                        obs = VisionObservation.model_validate(raw)
                    except Exception as exc:
                        await ws.send_json({"type": "error", "detail": f"Payload inválido: {exc}"})
                        continue
                    result = await orchestrator.handle_vision_observation(obs)
                    await ws.send_json({"type": "ack", **result})
        except WebSocketDisconnect:
            pass
        finally:
            await orchestrator.unregister_vision(raw_side, ws)

    @app.websocket("/ws/dashboard")
    async def ws_dashboard(ws: WebSocket) -> None:
        await ws.accept()
        await orchestrator.register_dashboard(ws)
        try:
            while True:
                msg = await ws.receive_text()
                if msg.strip().lower() in ("ping", "refresh"):
                    await ws.send_json({"type": "snapshot", "data": await orchestrator.get_snapshot()})
        except WebSocketDisconnect:
            pass
        finally:
            await orchestrator.unregister_dashboard(ws)

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    cfg = load_config()
    uvicorn.run("main:app", host=cfg.server.host, port=cfg.server.port, log_level=cfg.server.log_level)
