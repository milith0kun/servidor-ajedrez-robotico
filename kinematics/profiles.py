"""Perfiles geométricos, límites y calibración de tablero para los dos brazos."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


@dataclass
class DHRow:
    """Fila estándar Denavit-Hartenberg (unidades en cm y grados)."""

    alpha_deg: float
    a_cm: float
    d_cm: float
    theta0_deg: float


@dataclass
class JointCal:
    name: str
    min_deg: float
    max_deg: float
    home_deg: float
    kin_zero_deg: float
    kin_dir: int = 1  # +1 o -1


@dataclass
class PlanarArmProfile:
    """Perfil geométrico del Brazo 1 (`brazo-robotico`: app Flutter + control_brazo_ik.py)."""

    profile_id: Literal["brazo_app_planar"] = "brazo_app_planar"
    # Longitudes en cm (idénticas a control_brazo_ik.py / arm_kinematics.dart)
    base_h_cm: float = 6.9   # 5.4 + 1.5
    l1_cm: float = 10.5
    l2_cm: float = 12.5
    l3_cm: float = 17.5
    # Sentidos de giro [base, hombro, codo, muñeca]
    signs: list[int] = field(default_factory=lambda: [1, -1, 1, 1])
    limits: list[tuple[float, float]] = field(
        default_factory=lambda: [
            (0.0, 180.0),
            (30.0, 150.0),
            (30.0, 150.0),
            (0.0, 180.0),
            (0.0, 180.0),
            (70.0, 140.0),
        ]
    )
    home_angles: list[float] = field(default_factory=lambda: [90.0, 90.0, 90.0, 90.0, 90.0, 90.0])
    retract_angles: list[float] = field(default_factory=lambda: [90.0, 90.0, 120.0, 60.0, 90.0, 70.0])
    # Calibración afín de tablero (cm en marco del brazo: centro de a1, h1, a8)
    # Con base a ~19 cm del borde cercano -> a1 a x=20.5 cm y z_clear=5.0 cm (incluye fila 1: f1, g1, etc.)
    a1: tuple[float, float] = (20.5, 10.5)
    h1: tuple[float, float] = (20.5, -10.5)
    a8: tuple[float, float] = (41.5, 10.5)
    z_table_cm: float = 0.0
    z_grip_cm: float = 1.5
    z_clear_cm: float = 5.0
    max_phi_dev_deg: float = 65.0
    grip_open_deg: float = 70.0
    grip_close_deg: float = 125.0
    discard_xy: tuple[float, float] = (18.0, 18.0)


@dataclass
class DHArmProfile:
    """Perfil geométrico D-H 6-DOF del Brazo 2 (`BrazoRobotica`: ESP32-CAM + PCA9685).

    Se expresan internamente en cm (convirtiendo de mm de config.h / config.cpp).
    """

    profile_id: Literal["brazo_dh_6dof"] = "brazo_dh_6dof"
    joints: list[JointCal] = field(
        default_factory=lambda: [
            JointCal("Base", 0.0, 360.0, 180.0, 180.0, 1),
            JointCal("Shoulder", 0.0, 180.0, 90.0, 90.0, 1),
            JointCal("Elbow", 0.0, 180.0, 90.0, 90.0, 1),
            JointCal("Wrist", 0.0, 360.0, 180.0, 180.0, 1),
            JointCal("Hand", 0.0, 180.0, 90.0, 90.0, 1),
            JointCal("Gripper", 0.0, 180.0, 90.0, 90.0, 1),
        ]
    )
    # Coincide con DEFAULT_DH_PARAMS de BrazoRobotica/config.cpp (mm -> cm)
    dh: list[DHRow] = field(
        default_factory=lambda: [
            DHRow(-90.0, 0.0, 7.0, 0.0),      # J0 Base (L0=70mm)
            DHRow(0.0, 10.5, 0.0, -90.0),     # J1 Shoulder (L1=105mm)
            DHRow(90.0, 0.0, 0.0, 90.0),      # J2 Elbow
            DHRow(-90.0, 0.0, 10.0, 0.0),     # J3 Wrist (L2=100mm)
            DHRow(90.0, 0.0, 0.0, 0.0),       # J4 Hand
            DHRow(0.0, 0.0, 12.0, 0.0),       # J5 Gripper (L3=120mm)
        ]
    )
    # Transformación del tablero (cm y grados). Calibrable al tablero real (ej. 3.0 cm/casilla).
    origin_cm: tuple[float, float, float] = (14.4, -2.1, -3.0)
    rot_deg: tuple[float, float, float] = (0.0, 0.0, 0.0)
    tile_size_cm: float = 3.0  # Real del tablero impreso (en config.h el default de test era 0.6 cm)
    approach_cm: float = 3.5
    grip_open_deg: float = 120.0
    grip_close_deg: float = 65.0
    capture_zone_cm: tuple[float, float, float] = (14.4, -14.0, -3.0)
    promo_pos_cm: tuple[float, float, float] = (14.4, 14.0, -3.0)


def default_profile(profile_id: str) -> PlanarArmProfile | DHArmProfile:
    if profile_id == "brazo_dh_6dof":
        return DHArmProfile()
    return PlanarArmProfile()
