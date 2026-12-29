"""Adaptador simulado para pruebas completas sin hardware conectado."""
from __future__ import annotations

import asyncio

from adapters.base import ArmAdapter, MoveExecutionResult
from config import ArmConfigEntry
from core.protocol import ChessMoveSpec, ColorSide
from kinematics.fk_ik_service import KinematicsHub


class MockArmAdapter(ArmAdapter):
    def __init__(
        self,
        color: ColorSide,
        cfg: ArmConfigEntry,
        kinematics: KinematicsHub,
        step_delay_s: float = 0.25,
    ):
        super().__init__(color, cfg, kinematics)
        self.step_delay_s = step_delay_s
        self._connected = True
        self.history: list[str] = []

    async def execute_move(self, move: ChessMoveSpec) -> MoveExecutionResult:
        if self._emergency:
            return MoveExecutionResult(False, "Parada de emergencia activa en brazo simulado")
        async with self._lock:
            self._moving = True
            self._last_error = None
            try:
                # Simula cálculo FK/IK sobre casilla destino para telemetría realista
                try:
                    ik = self.kinematics.inverse_square(self.color, move.to_sq)
                    if ik["ok"] and ik["angles"]:
                        self._angles = list(ik["angles"])
                except Exception:
                    pass
                await asyncio.sleep(self.step_delay_s)
                if self._emergency:
                    return MoveExecutionResult(False, "Interrumpido por parada de emergencia")
                self.history.append(move.uci)
                return MoveExecutionResult(
                    True,
                    f"[MOCK {self.color}] Jugada {move.san} ({move.uci}) completada",
                    steps_executed=2 if (move.is_capture or move.is_castling) else 1,
                )
            finally:
                self._moving = False

    async def retract(self) -> MoveExecutionResult:
        if self._emergency:
            return MoveExecutionResult(False, "Parada de emergencia activa")
        async with self._lock:
            self._moving = True
            try:
                await asyncio.sleep(min(0.15, self.step_delay_s))
                self._angles = (
                    [180.0, 90.0, 90.0, 180.0, 90.0, 90.0]
                    if self.cfg.kinematics_profile == "brazo_dh_6dof"
                    else [90.0, 90.0, 120.0, 60.0, 90.0, 70.0]
                )
                return MoveExecutionResult(True, f"[MOCK {self.color}] Brazo retirado a reposo")
            finally:
                self._moving = False

    async def stop(self) -> None:
        self._moving = False

    async def emergency_stop(self) -> None:
        self._emergency = True
        self._moving = False
        self._last_error = "Parada de emergencia activada"
