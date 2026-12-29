"""Adaptador WebSocket para Brazo 2 (`BrazoRobotica` ESP32-CAM / ESP32-S3 + PCA9685).

Protocolo en `BrazoRobotica/arduino/BrazoRobotica/robot_controller.cpp`:
  - URL: `ws://<ip>:80/ws`
  - Enviar jugada:
      {"type":"chess_move","from":"e2","to":"e4","capture":false,"promotion":false,
       "castling":false,"enPassant":false,"mode":"all"}
  - Respuestas del ESP32:
      {"type":"chess_result","ok":true,"state":"done"|"moving"|"error","msg":"..."}
      {"type":"status","angles":[...],"tip":[mm...],"moving":bool,"estop":bool,...}
  - Al finalizar, `chess_controller.cpp` deja el brazo encima de la casilla destino:
    este adaptador envía automáticamente `{"type":"home"}` y espera `moving == false`
    para despejar la cámara cenital.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Optional

import websockets

from adapters.base import ArmAdapter, MoveExecutionResult
from config import ArmConfigEntry
from core.protocol import ArmStatus, ChessMoveSpec, ColorSide
from kinematics.fk_ik_service import KinematicsHub


class Esp32WsArmAdapter(ArmAdapter):
    def __init__(self, color: ColorSide, cfg: ArmConfigEntry, kinematics: KinematicsHub):
        super().__init__(color, cfg, kinematics)
        self._ws_url = cfg.ws_url
        self._tip_mm: Optional[list[float]] = None
        self._pwm_online: bool = False
        self._camera_ready: bool = False
        self._last_probe_ts: float = 0.0

    def _update_from_status(self, msg: dict[str, Any]) -> None:
        if isinstance(msg.get("angles"), list) and len(msg["angles"]) == 6:
            self._angles = [float(a) for a in msg["angles"]]
        if isinstance(msg.get("tip"), list) and len(msg["tip"]) == 3:
            self._tip_mm = [float(v) for v in msg["tip"]]
        self._moving = bool(msg.get("moving", False))
        self._emergency = bool(msg.get("estop", False))
        self._pwm_online = bool(msg.get("pwm", False))
        self._camera_ready = bool(msg.get("camera", False))

    async def connect(self) -> bool:
        try:
            async with websockets.connect(self._ws_url, open_timeout=4.0, close_timeout=2.0) as ws:
                self._connected = True
                # Espera un primer mensaje de config o status
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                    data = json.loads(raw)
                    if data.get("type") == "status":
                        self._update_from_status(data)
                except asyncio.TimeoutError:
                    pass
                self._last_error = None
                return True
        except Exception as exc:
            self._connected = False
            self._last_error = f"No se pudo conectar a {self._ws_url}: {exc}"
            return False

    async def get_status(self, force_probe: bool = False) -> ArmStatus:
        now = time.monotonic()
        should_probe = force_probe or (now - self._last_probe_ts >= 3.0)
        if not self._moving and should_probe:
            self._last_probe_ts = now
            try:
                async with websockets.connect(
                    self._ws_url, open_timeout=0.7, close_timeout=0.5
                ) as ws:
                    self._connected = True
                    self._last_error = None
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=0.4)
                        data = json.loads(raw)
                        if data.get("type") == "status":
                            self._update_from_status(data)
                    except asyncio.TimeoutError:
                        pass
            except Exception as exc:
                self._connected = False
                self._last_error = f"Sin conexión con ESP32 WS ({self._ws_url}): {exc}"
        tip_cm = (
            {
                "x": round(self._tip_mm[0] / 10.0, 2),
                "y": round(self._tip_mm[1] / 10.0, 2),
                "z": round(self._tip_mm[2] / 10.0, 2),
                "phi": -90.0,
            }
            if self._tip_mm
            else self._compute_tip_cm()
        )
        return ArmStatus(
            color=self.color,
            name=self.cfg.name,
            adapter=self.cfg.adapter,
            kinematics_mode=self.cfg.kinematics_mode,
            connected=self._connected,
            ready=self._connected and not self._emergency,
            moving=self._moving,
            emergency=self._emergency,
            angles=[round(a, 1) for a in self._angles],
            tip_cm=tip_cm,
            last_error=self._last_error,
            detail={
                "ws_url": self._ws_url,
                "pwm_online": self._pwm_online,
                "camera_ready": self._camera_ready,
            },
        )

    async def _wait_not_moving(self, ws: Any, timeout_s: float = 20.0) -> bool:
        deadline = time.monotonic() + timeout_s
        saw_moving = False
        while time.monotonic() < deadline:
            remaining = max(0.2, deadline - time.monotonic())
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=min(1.0, remaining))
            except asyncio.TimeoutError:
                continue
            try:
                data = json.loads(raw)
            except Exception:
                continue
            if data.get("type") == "status":
                self._update_from_status(data)
                if self._moving:
                    saw_moving = True
                elif saw_moving or time.monotonic() > (deadline - timeout_s + 0.6):
                    return True
        return not self._moving

    async def execute_move(self, move: ChessMoveSpec) -> MoveExecutionResult:
        if self._emergency:
            return MoveExecutionResult(False, "Parada de emergencia activa en Brazo 2")

        # Lock estricto porque WS chess_move en ESP32 sobrescribe jugadas en curso
        async with self._lock:
            self._moving = True
            self._last_error = None
            try:
                async with websockets.connect(
                    self._ws_url, open_timeout=5.0, close_timeout=2.0
                ) as ws:
                    self._connected = True
                    payload: dict[str, Any] = {
                        "type": "chess_move",
                        "from": move.from_sq.upper(),
                        "to": move.to_sq.upper(),
                        "capture": move.is_capture,
                        "promotion": move.is_promotion,
                        "castling": move.is_castling,
                        "enPassant": move.is_en_passant,
                        "mode": self.cfg.move_mode,
                        "preview": False,
                    }
                    if move.is_promotion and move.promo_world_pos:
                        # BrazoRobotica espera mm
                        payload["promoPos"] = [v * 10.0 for v in move.promo_world_pos]

                    await ws.send(json.dumps(payload))

                    deadline = time.monotonic() + self.cfg.timeout_s
                    while time.monotonic() < deadline:
                        raw = await asyncio.wait_for(
                            ws.recv(), timeout=max(1.0, deadline - time.monotonic())
                        )
                        data = json.loads(raw)
                        mtype = data.get("type")
                        if mtype == "status":
                            self._update_from_status(data)
                        elif mtype == "error":
                            msg = data.get("msg", "Error del controlador ESP32")
                            self._last_error = msg
                            return MoveExecutionResult(False, msg)
                        elif mtype == "chess_result":
                            state = data.get("state")
                            if state == "done" and data.get("ok"):
                                if self.cfg.auto_home_after_move:
                                    await ws.send(json.dumps({"type": "home"}))
                                    await self._wait_not_moving(ws, timeout_s=15.0)
                                return MoveExecutionResult(
                                    True,
                                    data.get("msg", f"Jugada {move.san} completada"),
                                    steps_executed=len(data.get("steps", [])) or 1,
                                )
                            if state == "error" or not data.get("ok"):
                                msg = data.get("msg", "Fallo al planificar/ejecutar jugada")
                                self._last_error = msg
                                return MoveExecutionResult(False, msg)

                    self._last_error = "Timeout esperando chess_result=done del ESP32"
                    return MoveExecutionResult(False, self._last_error)
            except Exception as exc:
                self._connected = False
                self._last_error = f"Error WS Brazo 2 ({self._ws_url}): {exc}"
                return MoveExecutionResult(False, self._last_error)
            finally:
                self._moving = False

    async def retract(self) -> MoveExecutionResult:
        async with self._lock:
            self._moving = True
            try:
                async with websockets.connect(
                    self._ws_url, open_timeout=5.0, close_timeout=2.0
                ) as ws:
                    self._connected = True
                    await ws.send(json.dumps({"type": "home"}))
                    await self._wait_not_moving(ws, timeout_s=15.0)
                    return MoveExecutionResult(True, "Brazo 2 en posición home")
            except Exception as exc:
                self._last_error = str(exc)
                return MoveExecutionResult(False, str(exc))
            finally:
                self._moving = False

    async def stop(self) -> None:
        await self.emergency_stop()

    async def emergency_stop(self) -> None:
        self._emergency = True
        self._moving = False
        try:
            async with websockets.connect(self._ws_url, open_timeout=3.0, close_timeout=1.0) as ws:
                await ws.send(json.dumps({"type": "emergency_stop"}))
        except Exception:
            pass
