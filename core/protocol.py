"""Modelos de datos y contratos JSON para Visión, Brazos y Dashboard."""
from __future__ import annotations

from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

ColorSide = Literal["blancas", "negras"]


class OrchestratorState(str, Enum):
    IDLE = "IDLE"
    WAIT_VISION = "WAIT_VISION"
    ENGINE_THINKING = "ENGINE_THINKING"
    ARM_EXECUTING = "ARM_EXECUTING"
    ARM_RETRACTING = "ARM_RETRACTING"
    VERIFY_BOARD = "VERIFY_BOARD"
    GAME_OVER = "GAME_OVER"
    EMERGENCY_HALT = "EMERGENCY_HALT"


class ChessMoveSpec(BaseModel):
    """Descripción completa de una jugada validada para enviar a cualquier brazo."""

    uci: str
    san: str
    color: ColorSide
    from_sq: str
    to_sq: str
    piece: str  # P, N, B, R, Q, K
    is_capture: bool = False
    capture_sq: Optional[str] = None
    is_castling: bool = False
    rook_from: Optional[str] = None
    rook_to: Optional[str] = None
    is_en_passant: bool = False
    is_promotion: bool = False
    promotion_piece: Optional[str] = None  # q, r, b, n
    promo_world_pos: Optional[list[float]] = None  # [x, y, z] si aplica
    resulting_fen: str = ""


class ArmStatus(BaseModel):
    color: ColorSide
    name: str
    adapter: str
    kinematics_mode: str
    connected: bool = False
    ready: bool = False
    moving: bool = False
    emergency: bool = False
    angles: list[float] = Field(default_factory=lambda: [90.0] * 6)
    tip_cm: Optional[dict[str, float]] = None  # x, y, z, phi
    last_error: Optional[str] = None
    detail: dict[str, Any] = Field(default_factory=dict)


class VisionObservation(BaseModel):
    """Mensaje enviado por cualquiera de las 2 PCs de visión (entrega_v2)."""

    type: Literal["board_observation", "heartbeat"] = "board_observation"
    side: ColorSide
    fen: Optional[str] = None
    detected_uci: Optional[str] = None
    best_move_uci: Optional[str] = None
    eval_cp: Optional[int] = None
    confidence: Optional[float] = None
    camera_ok: bool = True
    aruco_ok: bool = True
    fps: Optional[float] = None
    ts: Optional[float] = None


class ManualMoveRequest(BaseModel):
    uci: str
    execute_on_arm: bool = True


class GameModeRequest(BaseModel):
    board_mode: Optional[Literal["shared_board", "two_boards"]] = None
    game_mode: Optional[
        Literal[
            "robot_vs_robot",
            "human_vs_robot_white",
            "human_vs_robot_black",
            "manual",
        ]
    ] = None
    verify_after_arm_move: Optional[bool] = None


class FKRequest(BaseModel):
    color: ColorSide
    angles: list[float] = Field(min_length=4, max_length=6)


class IKRequest(BaseModel):
    color: ColorSide
    x_cm: float
    y_cm: float
    z_cm: float
    phi_deg: float = -90.0
    method: Literal["auto", "analytic", "ga", "de"] = "auto"
    adjust_phi: bool = True
    seed_angles: Optional[list[float]] = None


class SquareIKRequest(BaseModel):
    color: ColorSide
    square: str
    z_offset_cm: float = 0.0
    phi_deg: float = -90.0
    method: Literal["auto", "analytic", "ga", "de"] = "auto"


class JointMoveRequest(BaseModel):
    joint: int = Field(ge=0, le=5)
    angle: float = Field(ge=0.0, le=360.0)
    speed_dps: Optional[int] = Field(default=None, ge=1, le=180)
