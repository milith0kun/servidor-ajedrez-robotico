"""Adaptador TCP directo para ESP32 en WiFi.

Soporta dos modos de firmware por TCP:
  1. `raw_angles`: firmware `brazo_blancas_wifi.ino` (`PING`, `STATUS`, `ON`,
     `OFF`, `STOP`, `HOME`, `V <vel>`, `A a0 a1 a2 a3 a4 a5`) combinado con la
     cinemática inversa centralizada del servidor (`KinematicsHub`).
  2. `protocolo_brazo`: protocolo ASCII de `entrega_v2/docs/PROTOCOLO_BRAZO.md`
     (`MODO POSICIONES` + `JUGADA PE2:E4` -> `OK JUGADA` -> `DONE`).
"""
from __future__ import annotations

import asyncio
import re
import time
from typing import Optional

from adapters.base import ArmAdapter, MoveExecutionResult
from config import ArmConfigEntry
from core.protocol import ArmStatus, ChessMoveSpec, ColorSide
from kinematics.fk_ik_service import KinematicsHub
from kinematics.profiles import PlanarArmProfile

_PIECE_ES = {"P": "P", "N": "C", "B": "A", "R": "T", "Q": "D", "K": "R"}
_PROMO_ES = {"q": "DAMA", "r": "TORRE", "b": "ALFIL", "n": "CABALLO"}
_STATUS_RE = re.compile(
    r"STATUS\s+enabled=(\d)\s+moving=(\d)\s+pca=(\d)\s+vel=([0-9.]+)\s+angles=([0-9.,\-]+)"
)


def format_protocolo_brazo(move: ChessMoveSpec) -> str:
    """Construye la línea `JUGADA ...` según `entrega_v2/docs/PROTOCOLO_BRAZO.md` v1.1."""
    p = _PIECE_ES.get(move.piece.upper(), "P")
    orig = move.from_sq.upper()
    dest = move.to_sq.upper()
    segs: list[str] = []

    if move.is_castling and move.rook_from and move.rook_to:
        segs.append(f"R{orig}:{dest}")
        segs.append(f"T{move.rook_from.upper()}:{move.rook_to.upper()}")
    elif move.is_en_passant and move.capture_sq:
        segs.append(f"P{move.capture_sq.upper()}:CEM")
        segs.append(f"P{orig}:{dest}")
    else:
        if move.is_capture:
            segs.append(f"P{dest}:CEM")
        if move.is_promotion and move.promotion_piece:
            promo = _PROMO_ES.get(move.promotion_piece.lower(), "DAMA")
            segs.append(f"{p}{orig}:{dest}={promo}")
            segs.append(f"P{dest}:CEM")
        else:
            segs.append(f"{p}{orig}:{dest}")
    return "JUGADA " + ",".join(segs)


class Esp32TcpArmAdapter(ArmAdapter):
    def __init__(self, color: ColorSide, cfg: ArmConfigEntry, kinematics: KinematicsHub):
        super().__init__(color, cfg, kinematics)
        self._enabled: bool = False
        self._pca_online: bool = False
        self._hw_moving: bool = False
        self._last_probe_ts: float = 0.0

    async def _send_cmd(self, cmd: str, timeout_s: float = 3.0) -> str:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.cfg.tcp_host, self.cfg.tcp_port),
            timeout=timeout_s,
        )
        try:
            writer.write((cmd.strip() + "\n").encode("ascii"))
            await writer.drain()
            raw = await asyncio.wait_for(reader.readline(), timeout=timeout_s)
            return raw.decode("utf-8", errors="replace").strip()
        finally:
            writer.close()
            await writer.wait_closed()

    def _parse_status_line(self, line: str) -> bool:
        m = _STATUS_RE.search(line)
        if not m:
            return False
        self._enabled = m.group(1) == "1"
        self._hw_moving = m.group(2) == "1"
        self._pca_online = m.group(3) == "1"
        parts = [float(x) for x in m.group(5).split(",") if x]
        if len(parts) == 6:
            self._angles = parts
        return True

    async def connect(self) -> bool:
        try:
            if self.cfg.tcp_protocol == "raw_angles":
                resp = await self._send_cmd("STATUS", timeout_s=3.0)
                if self._parse_status_line(resp) or resp == "PONG":
                    self._connected = True
                    self._last_error = None
                    return True
                # Fallback a PING si es firmware sin STATUS
                if await self._send_cmd("PING", timeout_s=3.0) == "PONG":
                    self._connected = True
                    self._last_error = None
                    return True
            else:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.cfg.tcp_host, self.cfg.tcp_port),
                    timeout=3.0,
                )
                writer.close()
                await writer.wait_closed()
                self._connected = True
                self._last_error = None
                return True
        except Exception as exc:
            self._connected = False
            self._last_error = f"TCP {self.cfg.tcp_host}:{self.cfg.tcp_port} inaccesible: {exc}"
        return False

    async def get_status(self, force_probe: bool = False) -> ArmStatus:
        now = time.monotonic()
        should_probe = force_probe or (now - self._last_probe_ts >= 2.0)
        # NUNCA abrir una 2da conexión TCP mientras execute_move/retract sostiene el lock,
        # porque el ESP32 acepta 1 cliente TCP a la vez y cerraría la secuencia en curso.
        if (
            self.cfg.tcp_protocol == "raw_angles"
            and not self._moving
            and not self._lock.locked()
            and should_probe
        ):
            self._last_probe_ts = now
            try:
                resp = await self._send_cmd("STATUS", timeout_s=0.9)
                if self._parse_status_line(resp):
                    self._connected = True
                    self._last_error = None
            except Exception as exc:
                self._connected = False
                self._last_error = f"Sin conexión con ESP32 TCP ({self.cfg.tcp_host}:{self.cfg.tcp_port}): {exc}"
        st = await super().get_status()
        st.detail = {
            "tcp": f"{self.cfg.tcp_host}:{self.cfg.tcp_port}",
            "protocol": self.cfg.tcp_protocol,
            "servos_enabled": self._enabled,
            "pca9685_online": self._pca_online,
        }
        return st

    async def _wait_until_stopped(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        timeout_s: float = 15.0,
    ) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._emergency:
                return False
            writer.write(b"STATUS\n")
            await writer.drain()
            raw = await asyncio.wait_for(reader.readline(), timeout=3.0)
            line = raw.decode("utf-8", errors="replace").strip()
            if self._parse_status_line(line) and not self._hw_moving:
                return True
            await asyncio.sleep(0.12)
        return False

    async def _send_raw_angles_sequence(self, waypoints: list[list[float]]) -> MoveExecutionResult:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.cfg.tcp_host, self.cfg.tcp_port), timeout=4.0
        )
        try:
            # Verifica estado, fija velocidad fluida (45 deg/s) y habilita servos si estaban en OFF
            writer.write(b"STATUS\n")
            await writer.drain()
            st_line = (await asyncio.wait_for(reader.readline(), timeout=3.0)).decode(
                "utf-8", errors="replace"
            ).strip()
            has_status = self._parse_status_line(st_line)
            writer.write(b"V 45\n")
            await writer.drain()
            await asyncio.wait_for(reader.readline(), timeout=3.0)
            if has_status and not self._enabled:
                writer.write(b"ON\n")
                await writer.drain()
                await asyncio.wait_for(reader.readline(), timeout=3.0)
                self._enabled = True
                await asyncio.sleep(0.4)

            for ang in waypoints:
                if self._emergency:
                    writer.write(b"STOP\n")
                    await writer.drain()
                    return MoveExecutionResult(False, "Interrumpido por parada de emergencia")
                line = "A " + " ".join(f"{a:.1f}" for a in ang) + "\n"
                writer.write(line.encode("ascii"))
                await writer.drain()
                ack = (await asyncio.wait_for(reader.readline(), timeout=3.0)).decode(
                    "utf-8", errors="replace"
                ).strip()
                if ack.startswith("ERR"):
                    return MoveExecutionResult(False, f"ESP32 rechazó pose: {ack}")
                self._angles = list(ang)
                if has_status:
                    await self._wait_until_stopped(reader, writer, timeout_s=15.0)
                else:
                    await asyncio.sleep(0.75)
            return MoveExecutionResult(True, f"{len(waypoints)} poses ejecutadas por WiFi TCP", len(waypoints))
        finally:
            writer.close()
            await writer.wait_closed()

    def _plan_transfer_xy(
        self,
        src_xy: tuple[float, float],
        dst_xy: tuple[float, float],
        prof: PlanarArmProfile,
        seed: list[float],
    ) -> tuple[Optional[list[list[float]]], str, list[float]]:
        z_grip = prof.z_table_cm + prof.z_grip_cm
        z_clear = prof.z_table_cm + prof.z_clear_cm
        g_open = prof.grip_open_deg
        g_close = prof.grip_close_deg

        steps_xyz = [
            (src_xy[0], src_xy[1], z_clear, g_open),
            (src_xy[0], src_xy[1], z_grip, g_open),
            (src_xy[0], src_xy[1], z_grip, g_close),
            (src_xy[0], src_xy[1], z_clear, g_close),
            (dst_xy[0], dst_xy[1], z_clear, g_close),
            (dst_xy[0], dst_xy[1], z_grip, g_close),
            (dst_xy[0], dst_xy[1], z_grip, g_open),
            (dst_xy[0], dst_xy[1], z_clear, g_open),
        ]
        plan: list[list[float]] = []
        cur_seed = list(seed)
        for x, y, z, grip in steps_xyz:
            ik = self.kinematics.inverse(
                self.color, x, y, z, phi_deg=-90.0, adjust_phi=True, seed=cur_seed
            )
            if not ik.ok or not ik.angles:
                return None, f"IK falló en ({x:.1f},{y:.1f},{z:.1f}) cm: {ik.note}", cur_seed
            ang = list(ik.angles)
            ang[5] = grip
            plan.append(ang)
            cur_seed = ang
        return plan, "OK", cur_seed

    async def execute_move(self, move: ChessMoveSpec) -> MoveExecutionResult:
        if self._emergency:
            return MoveExecutionResult(False, "Parada de emergencia activa")
        async with self._lock:
            self._moving = True
            self._last_error = None
            try:
                if self.cfg.tcp_protocol == "protocolo_brazo":
                    reader, writer = await asyncio.wait_for(
                        asyncio.open_connection(self.cfg.tcp_host, self.cfg.tcp_port),
                        timeout=4.0,
                    )
                    try:
                        writer.write(b"MODO POSICIONES\n")
                        await writer.drain()
                        resp = (await asyncio.wait_for(reader.readline(), timeout=3.0)).decode().strip()
                        if not resp.startswith("OK MODO"):
                            return MoveExecutionResult(False, f"Handshake fallido: {resp!r}")

                        cmd = format_protocolo_brazo(move)
                        writer.write((cmd + "\n").encode("ascii"))
                        await writer.drain()
                        ack = (await asyncio.wait_for(reader.readline(), timeout=5.0)).decode().strip()
                        if not ack.startswith("OK JUGADA"):
                            return MoveExecutionResult(False, f"Rechazado por brazo: {ack!r}")

                        done = (
                            await asyncio.wait_for(reader.readline(), timeout=self.cfg.timeout_s)
                        ).decode().strip()
                        if done.startswith("DONE"):
                            return MoveExecutionResult(True, f"{cmd} -> DONE")
                        return MoveExecutionResult(False, f"Respuesta inesperada: {done!r}")
                    finally:
                        writer.close()
                        await writer.wait_closed()

                # Modo `raw_angles`: IK centralizada del servidor -> secuencia de poses al ESP32
                prof = self.kinematics.get_profile(self.color)
                if not isinstance(prof, PlanarArmProfile):
                    return MoveExecutionResult(False, "Perfil no planar en modo raw_angles")

                transfers: list[tuple[tuple[float, float], tuple[float, float]]] = []
                sq_xy = lambda sq: self.kinematics.square_to_xyz(self.color, sq, 0.0)[:2]

                if move.is_castling and move.rook_from and move.rook_to:
                    transfers.append((sq_xy(move.from_sq), sq_xy(move.to_sq)))
                    transfers.append((sq_xy(move.rook_from), sq_xy(move.rook_to)))
                elif move.is_en_passant and move.capture_sq:
                    transfers.append((sq_xy(move.capture_sq), prof.discard_xy))
                    transfers.append((sq_xy(move.from_sq), sq_xy(move.to_sq)))
                else:
                    if move.is_capture:
                        transfers.append((sq_xy(move.to_sq), prof.discard_xy))
                    transfers.append((sq_xy(move.from_sq), sq_xy(move.to_sq)))

                full_plan: list[list[float]] = []
                seed = list(self._angles)
                for src_xy, dst_xy in transfers:
                    seg, note, seed = self._plan_transfer_xy(src_xy, dst_xy, prof, seed)
                    if seg is None:
                        self._last_error = note
                        return MoveExecutionResult(False, note)
                    full_plan.extend(seg)

                # Retira a pose de reposo erguida para despejar tablero y cámara
                full_plan.append([90.0, 90.0, 90.0, 90.0, 90.0, prof.grip_open_deg])
                return await self._send_raw_angles_sequence(full_plan)
            except Exception as exc:
                self._last_error = str(exc)
                return MoveExecutionResult(False, str(exc))
            finally:
                self._moving = False

    async def retract(self) -> MoveExecutionResult:
        if self.cfg.tcp_protocol != "raw_angles":
            return MoveExecutionResult(True, "Retiro manejado por firmware PROTOCOLO_BRAZO")
        prof = self.kinematics.get_profile(self.color)
        pose = (
            [90.0, 90.0, 90.0, 90.0, 90.0, prof.grip_open_deg]
            if isinstance(prof, PlanarArmProfile)
            else [j.home_deg for j in prof.joints]
        )
        async with self._lock:
            self._moving = True
            try:
                return await self._send_raw_angles_sequence([pose])
            except Exception as exc:
                self._last_error = str(exc)
                return MoveExecutionResult(False, str(exc))
            finally:
                self._moving = False

    async def enable_servos(self, speed_dps: int = 20) -> MoveExecutionResult:
        try:
            await self._send_cmd(f"V {max(1, min(180, speed_dps))}", timeout_s=2.0)
            resp = await self._send_cmd("ON", timeout_s=2.0)
            self._enabled = True
            self._last_probe_ts = 0.0
            return MoveExecutionResult(True, resp)
        except Exception as exc:
            self._last_error = str(exc)
            return MoveExecutionResult(False, str(exc))

    async def disable_servos(self) -> MoveExecutionResult:
        try:
            resp = await self._send_cmd("OFF", timeout_s=2.0)
            self._enabled = False
            self._last_probe_ts = 0.0
            return MoveExecutionResult(True, resp)
        except Exception as exc:
            self._last_error = str(exc)
            return MoveExecutionResult(False, str(exc))

    async def set_joint(self, joint_id: int, angle: float, speed_dps: Optional[int] = None) -> MoveExecutionResult:
        if not (0 <= joint_id <= 5):
            return MoveExecutionResult(False, "joint_id debe estar entre 0 y 5")
        try:
            if speed_dps is not None:
                await self._send_cmd(f"V {max(1, min(180, speed_dps))}", timeout_s=2.0)
            if not self._enabled:
                await self._send_cmd("ON", timeout_s=2.0)
                self._enabled = True
            resp = await self._send_cmd(f"S {joint_id} {angle:.1f}", timeout_s=2.0)
            self._angles[joint_id] = float(angle)
            self._last_probe_ts = 0.0
            return MoveExecutionResult(not resp.startswith("ERR"), resp)
        except Exception as exc:
            self._last_error = str(exc)
            return MoveExecutionResult(False, str(exc))

    async def stop(self) -> None:
        try:
            await self._send_cmd("STOP", timeout_s=2.0)
        except Exception:
            pass
        self._moving = False

    async def emergency_stop(self) -> None:
        self._emergency = True
        await self.stop()
