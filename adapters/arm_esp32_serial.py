"""Adaptador USB Serial (Plan B) para Brazo 2 (`BrazoRobotica` a 115200 8N1).

Habla exactamente el protocolo de `BrazoRobotica/arduino/BrazoRobotica/serial_interface.cpp`:
  - `ping()` -> `OK`
  - `move_piece(A2, A4, false, false, false)` -> `[SERIAL] ...` + `OK` | `ERROR`
  - `promotion(E7, E8, [x, y, z], is_capture)` -> `OK` | `ERROR`
  - `stop()` -> `OK`
"""
from __future__ import annotations

import asyncio
import time
from typing import Optional

import serial

from adapters.base import ArmAdapter, MoveExecutionResult
from config import ArmConfigEntry
from core.protocol import ChessMoveSpec, ColorSide
from kinematics.fk_ik_service import KinematicsHub


class Esp32SerialArmAdapter(ArmAdapter):
    def __init__(self, color: ColorSide, cfg: ArmConfigEntry, kinematics: KinematicsHub):
        super().__init__(color, cfg, kinematics)
        self._ser: Optional[serial.Serial] = None

    def _open_sync(self) -> bool:
        if self._ser and self._ser.is_open:
            return True
        s = serial.Serial()
        s.port = self.cfg.serial_port
        s.baudrate = self.cfg.baudrate
        s.timeout = 0.25
        if not self.cfg.native_usb:
            s.dtr = False
            s.rts = False
        s.open()
        time.sleep(0.4)
        s.reset_input_buffer()
        self._ser = s
        ok, _ = self._send_and_wait_sync("ping()", timeout_s=5.0)
        return ok

    def _send_and_wait_sync(self, cmd: str, timeout_s: float) -> tuple[bool, str]:
        if not self._ser or not self._ser.is_open:
            if not self._open_sync():
                return False, f"No se pudo abrir {self.cfg.serial_port}"
        assert self._ser is not None
        self._ser.reset_input_buffer()
        self._ser.write((cmd.strip() + "\n").encode("utf-8"))
        self._ser.flush()

        logs: list[str] = []
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            raw = self._ser.readline()
            if not raw:
                continue
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            if line == "OK":
                return True, logs[-1] if logs else "OK"
            if line == "ERROR":
                return False, logs[-1] if logs else "ERROR"
            logs.append(line)
        return False, f"Timeout ({timeout_s:.0f}s) esperando OK/ERROR de {self.cfg.serial_port}"

    async def connect(self) -> bool:
        try:
            ok = await asyncio.to_thread(self._open_sync)
            self._connected = ok
            if not ok:
                self._last_error = f"Sin respuesta PONG en {self.cfg.serial_port}"
            return ok
        except Exception as exc:
            self._connected = False
            self._last_error = str(exc)
            return False

    async def disconnect(self) -> None:
        if self._ser and self._ser.is_open:
            self._ser.close()
        self._ser = None
        self._connected = False

    async def execute_move(self, move: ChessMoveSpec) -> MoveExecutionResult:
        if self._emergency:
            return MoveExecutionResult(False, "Parada de emergencia activa")
        async with self._lock:
            self._moving = True
            self._last_error = None
            try:
                if move.is_promotion:
                    pos_mm = (
                        [v * 10.0 for v in move.promo_world_pos]
                        if move.promo_world_pos
                        else [144.0, 45.0, -30.0]
                    )
                    cap = "true" if move.is_capture else "false"
                    cmd = (
                        f"promotion({move.from_sq.upper()}, {move.to_sq.upper()}, "
                        f"[{pos_mm[0]:.1f}, {pos_mm[1]:.1f}, {pos_mm[2]:.1f}], {cap})"
                    )
                else:
                    cap = "true" if move.is_capture else "false"
                    cast = "true" if move.is_castling else "false"
                    ep = "true" if move.is_en_passant else "false"
                    cmd = f"move_piece({move.from_sq.upper()}, {move.to_sq.upper()}, {cap}, {cast}, {ep})"

                ok, detail = await asyncio.to_thread(
                    self._send_and_wait_sync, cmd, self.cfg.timeout_s
                )
                if not ok:
                    self._last_error = detail
                return MoveExecutionResult(ok, detail)
            except Exception as exc:
                self._last_error = str(exc)
                return MoveExecutionResult(False, str(exc))
            finally:
                self._moving = False

    async def retract(self) -> MoveExecutionResult:
        # La API USB Serial de BrazoRobotica no expone home() directo; se informa claramente.
        return MoveExecutionResult(
            True,
            "Nota: API Serial de BrazoRobotica no tiene comando home(); use WebSocket para retiro automático",
        )

    async def stop(self) -> None:
        await self.emergency_stop()

    async def emergency_stop(self) -> None:
        self._emergency = True
        self._moving = False
        try:
            await asyncio.to_thread(self._send_and_wait_sync, "stop()", 3.0)
        except Exception:
            pass
