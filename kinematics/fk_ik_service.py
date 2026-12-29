"""Servicio unificado de Cinemática Directa (FK), Inversa (IK) y mapa de alcance.

Soporta los dos modelos físicos reales presentes en el proyecto:
  1. `brazo_app_planar` (Grupo 1 - brazo-robotico): FK geométrica + IK analítica
     (codo arriba/abajo con ajuste de phi) + respaldo Genético/LM.
  2. `brazo_dh_6dof` (Grupo 2 - BrazoRobotica): FK homogénea D-H 4x4 + IK por
     optimización Differential Evolution (SciPy) en milisegundos en la PC.

Todas las salidas de posición están unificadas en centímetros (cm) y grados (°).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Optional

import numpy as np
from scipy.optimize import differential_evolution

from kinematics.profiles import DHArmProfile, PlanarArmProfile, default_profile


@dataclass
class FKResult:
    x_cm: float
    y_cm: float
    z_cm: float
    phi_deg: float
    approach_vec: tuple[float, float, float]
    joints_xyz_cm: list[list[float]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "x_cm": round(self.x_cm, 3),
            "y_cm": round(self.y_cm, 3),
            "z_cm": round(self.z_cm, 3),
            "phi_deg": round(self.phi_deg, 2),
            "approach": [round(v, 4) for v in self.approach_vec],
            "joints_xyz_cm": [[round(c, 3) for c in pt] for pt in self.joints_xyz_cm],
        }


@dataclass
class IKResult:
    ok: bool
    angles: Optional[list[float]]
    pos_error_cm: Optional[float]
    phi_error_deg: Optional[float]
    method: str
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "angles": [round(a, 2) for a in self.angles] if self.angles else None,
            "pos_error_cm": round(self.pos_error_cm, 4) if self.pos_error_cm is not None else None,
            "phi_error_deg": round(self.phi_error_deg, 2) if self.phi_error_deg is not None else None,
            "method": self.method,
            "note": self.note,
        }


def parse_square(sq: str) -> tuple[int, int]:
    s = sq.strip().lower()
    if len(s) != 2 or s[0] not in "abcdefgh" or s[1] not in "12345678":
        raise ValueError(f"Casilla inválida: {sq!r}")
    return ord(s[0]) - ord("a"), ord(s[1]) - ord("1")


# ==============================================================================
#  MODELO 1: Brazo 1 (Planar + Azimut — brazo-robotico)
# ==============================================================================

def _planar_servo_to_geo(servos4: list[float], p: PlanarArmProfile) -> list[float]:
    return [
        p.signs[0] * (servos4[0] - 90.0),
        90.0 + p.signs[1] * (servos4[1] - 90.0),
        p.signs[2] * (servos4[2] - 90.0),
        p.signs[3] * (servos4[3] - 90.0),
    ]


def _planar_geo_to_servo(th: list[float], p: PlanarArmProfile) -> list[float]:
    return [
        90.0 + p.signs[0] * th[0],
        90.0 + p.signs[1] * (th[1] - 90.0),
        90.0 + p.signs[2] * th[2],
        90.0 + p.signs[3] * th[3],
    ]


def fk_planar(servos: list[float], p: PlanarArmProfile) -> FKResult:
    t0, t1, t2, t3 = [math.radians(a) for a in _planar_servo_to_geo(servos[:4], p)]
    a1, a2, a3 = t1, t1 + t2, t1 + t2 + t3

    pts: list[list[float]] = [[0.0, 0.0, 0.0], [0.0, 0.0, p.base_h_cm]]
    r, z = 0.0, p.base_h_cm
    for length, ang in ((p.l1_cm, a1), (p.l2_cm, a2), (p.l3_cm, a3)):
        r += length * math.cos(ang)
        z += length * math.sin(ang)
        pts.append([r * math.cos(t0), r * math.sin(t0), z])

    tip = pts[-1]
    approach = (
        math.cos(a3) * math.cos(t0),
        math.cos(a3) * math.sin(t0),
        math.sin(a3),
    )
    return FKResult(
        x_cm=tip[0],
        y_cm=tip[1],
        z_cm=tip[2],
        phi_deg=math.degrees(a3),
        approach_vec=approach,
        joints_xyz_cm=pts,
    )


def _planar_analytic_single(
    x: float,
    y: float,
    z: float,
    phi_deg: float,
    p: PlanarArmProfile,
    seed: Optional[list[float]] = None,
) -> tuple[Optional[list[float]], str]:
    phi = math.radians(phi_deg)
    th0 = math.atan2(y, x)
    r = math.hypot(x, y) - p.l3_cm * math.cos(phi)
    zz = (z - p.base_h_cm) - p.l3_cm * math.sin(phi)
    denom = 2.0 * p.l1_cm * p.l2_cm
    d_val = (r * r + zz * zz - p.l1_cm**2 - p.l2_cm**2) / denom
    if abs(d_val) > 1.0 + 1e-9:
        return None, "Fuera de alcance geométrico"
    d_val = max(-1.0, min(1.0, d_val))

    candidates: list[tuple[float, int, list[float], str]] = []
    errors: list[str] = []
    for idx, sign in enumerate((-1, +1)):
        label = "codo arriba" if sign < 0 else "codo abajo"
        th2 = math.atan2(sign * math.sqrt(max(0.0, 1.0 - d_val * d_val)), d_val)
        th1 = math.atan2(zz, r) - math.atan2(
            p.l2_cm * math.sin(th2), p.l1_cm + p.l2_cm * math.cos(th2)
        )
        th3 = phi - th1 - th2
        servos4 = _planar_geo_to_servo(
            [math.degrees(th0), math.degrees(th1), math.degrees(th2), math.degrees(th3)],
            p,
        )
        bad = [
            f"J{i}={servos4[i]:.1f}∉[{p.limits[i][0]:.0f},{p.limits[i][1]:.0f}]"
            for i in range(4)
            if servos4[i] < p.limits[i][0] - 1e-6 or servos4[i] > p.limits[i][1] + 1e-6
        ]
        if bad:
            errors.append(f"{label}: {', '.join(bad)}")
        else:
            cost = 0.0 if not seed else sum(abs(servos4[i] - seed[i]) for i in range(4))
            candidates.append((cost, idx, servos4, label))

    if not candidates:
        return None, "Fuera de límites de servo: " + " | ".join(errors)

    best = min(candidates, key=lambda c: (c[0], c[1]))
    tail = seed[4:6] if seed and len(seed) >= 6 else p.home_angles[4:6]
    return best[2] + list(tail), best[3]


def ik_planar(
    x: float,
    y: float,
    z: float,
    phi_deg: float,
    p: PlanarArmProfile,
    adjust_phi: bool = True,
    max_adjust_deg: int = 90,
    seed: Optional[list[float]] = None,
) -> IKResult:
    servos, note = _planar_analytic_single(x, y, z, phi_deg, p, seed)
    used_phi = phi_deg
    if servos is None and adjust_phi:
        for delta in range(1, max_adjust_deg + 1):
            for sign in (1, -1):
                cand_phi = phi_deg + sign * delta
                servos, n = _planar_analytic_single(x, y, z, cand_phi, p, seed)
                if servos is not None:
                    used_phi = cand_phi
                    note = f"{n} (phi ajustado {cand_phi:.0f}° vs {phi_deg:.0f}°)"
                    break
            if servos is not None:
                break

    if servos is None:
        return IKResult(False, None, None, None, "analytic_planar", note)

    fk = fk_planar(servos, p)
    pos_err = math.dist((fk.x_cm, fk.y_cm, fk.z_cm), (x, y, z))
    phi_err = abs(((used_phi - phi_deg + 180.0) % 360.0) - 180.0)
    return IKResult(True, servos, pos_err, phi_err, "analytic_planar", note)


def planar_square_to_xyz(sq: str, p: PlanarArmProfile, z_offset_cm: float = 0.0) -> tuple[float, float, float]:
    col, row = parse_square(sq)
    u, v = col / 7.0, row / 7.0
    x = p.a1[0] + u * (p.h1[0] - p.a1[0]) + v * (p.a8[0] - p.a1[0])
    y = p.a1[1] + u * (p.h1[1] - p.a1[1]) + v * (p.a8[1] - p.a1[1])
    return x, y, p.z_table_cm + p.z_grip_cm + z_offset_cm


# ==============================================================================
#  MODELO 2: Brazo 2 (D-H 4x4 6-DOF — BrazoRobotica)
# ==============================================================================

def _dh_matrix(alpha_deg: float, a: float, d: float, theta_deg: float) -> np.ndarray:
    al = math.radians(alpha_deg)
    th = math.radians(theta_deg)
    ct, st = math.cos(th), math.sin(th)
    ca, sa = math.cos(al), math.sin(al)
    return np.array(
        [
            [ct, -st * ca, st * sa, a * ct],
            [st, ct * ca, -ct * sa, a * st],
            [0.0, sa, ca, d],
            [0.0, 0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )


def fk_dh(servos: list[float], p: DHArmProfile) -> FKResult:
    full = list(servos) + [j.home_deg for j in p.joints[len(servos) :]]
    T = np.eye(4, dtype=np.float64)
    pts: list[list[float]] = [[0.0, 0.0, 0.0]]
    for i in range(6):
        jc = p.joints[i]
        row = p.dh[i]
        q_deg = (full[i] - jc.kin_zero_deg) * jc.kin_dir
        T = T @ _dh_matrix(row.alpha_deg, row.a_cm, row.d_cm, q_deg + row.theta0_deg)
        pts.append([float(T[0, 3]), float(T[1, 3]), float(T[2, 3])])

    tip = pts[-1]
    ax, ay, az = float(T[0, 2]), float(T[1, 2]), float(T[2, 2])
    pitch = math.degrees(math.asin(max(-1.0, min(1.0, az))))
    return FKResult(
        x_cm=tip[0],
        y_cm=tip[1],
        z_cm=tip[2],
        phi_deg=pitch,
        approach_vec=(ax, ay, az),
        joints_xyz_cm=pts,
    )


def ik_dh(
    x: float,
    y: float,
    z: float,
    phi_deg: float,
    p: DHArmProfile,
    seed: Optional[list[float]] = None,
    max_error_cm: float = 0.5,
) -> IKResult:
    seed_full = list(seed[:6]) if seed and len(seed) >= 6 else [j.home_deg for j in p.joints]
    bounds = [(j.min_deg, j.max_deg) for j in p.joints[:5]]
    yaw = math.atan2(y, x) if math.hypot(x, y) > 0.1 else 0.0
    ph = math.radians(phi_deg)
    a_des = np.array([math.cos(ph) * math.cos(yaw), math.cos(ph) * math.sin(yaw), math.sin(ph)])
    target = np.array([x, y, z], dtype=np.float64)
    gripper_angle = seed_full[5]

    def cost(q5: np.ndarray) -> float:
        fk = fk_dh(list(q5) + [gripper_angle], p)
        pos_err = float(np.linalg.norm(np.array([fk.x_cm, fk.y_cm, fk.z_cm]) - target))
        ori_err = float(np.linalg.norm(np.array(fk.approach_vec) - a_des))
        move_pen = sum(
            abs(float(q5[i]) - seed_full[i]) / max(1.0, p.joints[i].max_deg - p.joints[i].min_deg)
            for i in range(5)
        )
        return pos_err + 1.5 * ori_err + 0.05 * move_pen

    res = differential_evolution(
        cost,
        bounds=bounds,
        maxiter=90,
        popsize=12,
        tol=1e-4,
        seed=42,
        polish=True,
        x0=np.array(seed_full[:5], dtype=np.float64),
    )
    angles = [float(v) for v in res.x] + [gripper_angle]
    fk = fk_dh(angles, p)
    pos_err = math.dist((fk.x_cm, fk.y_cm, fk.z_cm), (x, y, z))
    phi_err = abs(((fk.phi_deg - phi_deg + 180.0) % 360.0) - 180.0)
    ok = pos_err <= max_error_cm
    note = "DE D-H 6-DOF convergido" if ok else f"Error {pos_err:.2f} cm excede {max_error_cm:.2f} cm"
    return IKResult(ok, angles if ok else None, pos_err, phi_err, "de_dh_6dof", note)


def dh_square_to_xyz(sq: str, p: DHArmProfile, z_offset_cm: float = 0.0) -> tuple[float, float, float]:
    col, row = parse_square(sq)
    rx, ry, rz = [math.radians(a) for a in p.rot_deg]
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    rot = np.array(
        [
            [cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx],
            [sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx],
            [-sy, cy * sx, cy * cx],
        ],
        dtype=np.float64,
    )
    local = np.array([col * p.tile_size_cm, row * p.tile_size_cm, z_offset_cm], dtype=np.float64)
    world = rot @ local + np.array(p.origin_cm, dtype=np.float64)
    return float(world[0]), float(world[1]), float(world[2])


# ==============================================================================
#  HUB UNIFICADO PARA AMBOS BRAZOS
# ==============================================================================

class KinematicsHub:
    """Centraliza FK, IK y verificación de alcance de ambos brazos."""

    def __init__(self, profiles: Optional[dict[str, PlanarArmProfile | DHArmProfile]] = None):
        self.profiles: dict[str, PlanarArmProfile | DHArmProfile] = profiles or {
            "blancas": default_profile("brazo_app_planar"),
            "negras": default_profile("brazo_dh_6dof"),
        }

    def get_profile(self, color: str) -> PlanarArmProfile | DHArmProfile:
        if color not in self.profiles:
            raise KeyError(f"Perfil no encontrado para color={color!r}")
        return self.profiles[color]

    def forward(self, color: str, angles: list[float]) -> FKResult:
        prof = self.get_profile(color)
        if isinstance(prof, PlanarArmProfile):
            return fk_planar(angles, prof)
        return fk_dh(angles, prof)

    def inverse(
        self,
        color: str,
        x_cm: float,
        y_cm: float,
        z_cm: float,
        phi_deg: float = -90.0,
        adjust_phi: bool = True,
        seed: Optional[list[float]] = None,
    ) -> IKResult:
        prof = self.get_profile(color)
        if isinstance(prof, PlanarArmProfile):
            return ik_planar(x_cm, y_cm, z_cm, phi_deg, prof, adjust_phi=adjust_phi, seed=seed)
        return ik_dh(x_cm, y_cm, z_cm, phi_deg, prof, seed=seed)

    def square_to_xyz(self, color: str, square: str, z_offset_cm: float = 0.0) -> tuple[float, float, float]:
        prof = self.get_profile(color)
        if isinstance(prof, PlanarArmProfile):
            return planar_square_to_xyz(square, prof, z_offset_cm)
        return dh_square_to_xyz(square, prof, z_offset_cm)

    def inverse_square(
        self,
        color: str,
        square: str,
        z_offset_cm: float = 0.0,
        phi_deg: float = -90.0,
        seed: Optional[list[float]] = None,
    ) -> dict[str, Any]:
        x, y, z = self.square_to_xyz(color, square, z_offset_cm)
        res = self.inverse(color, x, y, z, phi_deg=phi_deg, adjust_phi=True, seed=seed)
        return {
            "square": square.lower(),
            "target_cm": {"x": round(x, 3), "y": round(y, 3), "z": round(z, 3)},
            **res.to_dict(),
        }

    def workspace_map(self, color: str) -> dict[str, Any]:
        """Evalúa alcance en las 64 casillas del tablero (rápido para planar y aproximado por radio para D-H)."""
        prof = self.get_profile(color)
        squares: dict[str, dict[str, Any]] = {}
        reachable = 0
        for row in range(8):
            for col in range(8):
                sq = f"{chr(ord('a') + col)}{row + 1}"
                x, y, z = self.square_to_xyz(color, sq, 0.0)
                if isinstance(prof, PlanarArmProfile):
                    res = ik_planar(
                        x,
                        y,
                        z,
                        -90.0,
                        prof,
                        adjust_phi=True,
                        max_adjust_deg=int(prof.max_phi_dev_deg),
                    )
                    ok = res.ok
                    note = res.note
                else:
                    # Envolvente rápida de alcance esférico desde el hombro (0,0,L0)
                    l0 = prof.dh[0].d_cm
                    max_reach = prof.dh[1].a_cm + prof.dh[3].d_cm + prof.dh[5].d_cm
                    dist = math.dist((x, y, z), (0.0, 0.0, l0))
                    ok = 5.0 <= dist <= max_reach * 0.95
                    note = f"dist={dist:.1f} cm (max={max_reach:.1f} cm)"
                if ok:
                    reachable += 1
                squares[sq] = {
                    "x_cm": round(x, 2),
                    "y_cm": round(y, 2),
                    "z_cm": round(z, 2),
                    "reachable": ok,
                    "note": note,
                }
        return {
            "color": color,
            "profile": prof.profile_id,
            "reachable_count": reachable,
            "total": 64,
            "squares": squares,
        }
