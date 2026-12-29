"""Interfaz base para todos los adaptadores de brazos robóticos."""
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional

from config import ArmConfigEntry
from core.protocol import ArmStatus, ChessMoveSpec, ColorSide
from kinematics.fk_ik_service import KinematicsHub


@dataclass
class MoveExecutionResult:
    ok: bool
    message: str
    steps_executed: int = 1


class ArmAdapter(ABC):
    """Contrato común para controlar cualquier brazo sin acoplar el orquestador al hardware."""

    def __init__(self, color: ColorSide, cfg: ArmConfigEntry, kinematics: KinematicsHub):
        self.color = color
        self.cfg = cfg
        self.kinematics = kinematics
        self._lock = asyncio.Lock()
        self._connected = False
        self._moving = False
        self._emergency = False
        self._angles: list[float] = [90.0] * 6
        self._last_error: Optional[str] = None

    def _compute_tip_cm(self) -> Optional[dict[str, float]]:
        try:
            fk = self.kinematics.forward(self.color, self._angles)
            return {
                "x": round(fk.x_cm, 2),
                "y": round(fk.y_cm, 2),
                "z": round(fk.z_cm, 2),
                "phi": round(fk.phi_deg, 1),
            }
        except Exception:
            return None

    async def connect(self) -> bool:
        self._connected = True
        return True

    async def disconnect(self) -> None:
        self._connected = False

    async def get_status(self) -> ArmStatus:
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
            tip_cm=self._compute_tip_cm(),
            last_error=self._last_error,
        )

    @abstractmethod
    async def execute_move(self, move: ChessMoveSpec) -> MoveExecutionResult:
        """Ejecuta la jugada completa y retorna cuando el brazo termina."""

    @abstractmethod
    async def retract(self) -> MoveExecutionResult:
        """Lleva el brazo a pose de reposo/home para despejar la cámara cenital."""

    @abstractmethod
    async def stop(self) -> None:
        """Detiene el movimiento en curso sin bloquear el brazo."""

    @abstractmethod
    async def emergency_stop(self) -> None:
        """Parada de emergencia inmediata (bloquea nuevas órdenes)."""

    async def clear_emergency(self) -> None:
        """Rearma la parada de emergencia a nivel de servidor (si el hardware lo permite)."""
        self._emergency = False
        self._last_error = None
