"""Orquestador central de partida para los 4 nodos (2 Visión + 2 Brazos).

Mantiene la única fuente de verdad (`chess.Board`), la máquina de estados,
exclusión mutua en tablero compartido, pausa/verificación de cámaras, respaldo
opcional de Stockfish, puente UDP espectador y difusión en vivo al dashboard.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import chess
import chess.engine
from fastapi import WebSocket

from adapters.base import ArmAdapter
from adapters.factory import build_arm_adapter
from config import AppConfig, BASE_DIR
from core.protocol import (
    ChessMoveSpec,
    ColorSide,
    GameModeRequest,
    OrchestratorState,
    VisionObservation,
)
from core.spectator_bridge import SpectatorBridge, board_status_and_result
from kinematics.fk_ik_service import KinematicsHub
from kinematics.profiles import default_profile

logger = logging.getLogger(__name__)


@dataclass
class VisionNodeState:
    side: ColorSide
    connected: bool = False
    paused: bool = False
    camera_ok: bool = False
    aruco_ok: bool = False
    fps: Optional[float] = None
    confidence: Optional[float] = None
    last_fen: Optional[str] = None
    last_detected_uci: Optional[str] = None
    best_move_uci: Optional[str] = None
    best_move_for_fen: Optional[str] = None
    eval_cp: int = 0
    last_seen_ts: Optional[float] = None


def _bump_game_id(current: str) -> str:
    m = re.match(r"^(.*?)(\d+)$", current.strip())
    if m:
        return f"{m.group(1)}{int(m.group(2)) + 1}"
    return f"{current}_2"


class ChessOrchestrator:
    """Coordina tablero oficial, visión, motor, brazos, cinemática y dashboard."""

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.board = chess.Board()
        self.state: OrchestratorState = OrchestratorState.IDLE
        self.id_partida: str = cfg.game.id_partida
        self.board_mode: str = cfg.game.board_mode
        self.game_mode: str = cfg.game.game_mode
        self.verify_after_arm_move: bool = cfg.game.verify_after_arm_move

        # Cinemática unificada
        profiles = {
            side: default_profile(arm_cfg.kinematics_profile)
            for side, arm_cfg in cfg.arms.items()
        }
        self.kinematics = KinematicsHub(profiles=profiles)

        # Adaptadores de brazos
        self.arms: dict[ColorSide, ArmAdapter] = {
            "blancas": build_arm_adapter("blancas", cfg.arms["blancas"], self.kinematics),
            "negras": build_arm_adapter("negras", cfg.arms["negras"], self.kinematics),
        }

        # Conexiones WebSocket de visión (hasta múltiples o reemplazo por lado)
        self._vision_sockets: dict[ColorSide, set[WebSocket]] = {
            "blancas": set(),
            "negras": set(),
        }
        self._vision_state: dict[ColorSide, VisionNodeState] = {
            "blancas": VisionNodeState(side="blancas"),
            "negras": VisionNodeState(side="negras"),
        }

        # Conexiones WebSocket del dashboard
        self._dashboard_sockets: set[WebSocket] = set()

        # Puente UDP espectador
        self.spectator = SpectatorBridge(cfg.spectator)

        # Motor local Stockfish opcional
        self._engine: Optional[chess.engine.SimpleEngine] = None
        self._engine_path: Optional[str] = None
        self._engine_lock = asyncio.Lock()

        # Sincronización y exclusión mutua
        self._move_lock = asyncio.Lock()
        self._shared_board_lock = asyncio.Lock()
        self._expected_board_placement: Optional[str] = None
        self._last_unverified_spec: Optional[ChessMoveSpec] = None
        self._verify_timeout_task: Optional[asyncio.Task[None]] = None
        self._auto_reply_task: Optional[asyncio.Task[None]] = None
        self._autoplay_task: Optional[asyncio.Task[None]] = None

        # Historial y logs
        self.move_history: list[dict[str, Any]] = []
        self.events: deque[dict[str, Any]] = deque(maxlen=120)
        self.last_eval_cp: int = 0
        self.last_best_move: str = ""
        self.arms_swapped: bool = False
        self.vision_swapped: bool = False

    # ------------------------------------------------------------------
    #  Ciclo de vida
    # ------------------------------------------------------------------

    async def startup(self) -> None:
        self._log("info", "server", f"Iniciando orquestador (partida={self.id_partida}, modo={self.game_mode}, tablero={self.board_mode})")
        self._init_stockfish()
        await asyncio.gather(
            self._safe_connect_arm("blancas"),
            self._safe_connect_arm("negras"),
        )
        self.spectator.start_heartbeat(self._spectator_heartbeat_info)

    async def shutdown(self) -> None:
        self._cancel_background_tasks()
        await self.spectator.stop_heartbeat()
        self.spectator.close()
        if self._engine is not None:
            try:
                self._engine.quit()
            except Exception:
                pass
            self._engine = None
        await asyncio.gather(
            self.arms["blancas"].disconnect(),
            self.arms["negras"].disconnect(),
            return_exceptions=True,
        )

    async def _safe_connect_arm(self, side: ColorSide) -> None:
        try:
            ok = await self.arms[side].connect()
            self._log(
                "info" if ok else "warn",
                f"arm_{side}",
                f"Brazo {side} ({self.cfg.arms[side].adapter}): {'conectado' if ok else 'sin conexión inicial'}",
            )
        except Exception as exc:
            self._log("warn", f"arm_{side}", f"Fallo al conectar brazo {side}: {exc}")

    def _init_stockfish(self) -> None:
        raw_path = self.cfg.game.stockfish_path
        if not raw_path:
            return
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = (BASE_DIR / candidate).resolve()
        if not candidate.exists():
            self._log("info", "engine", f"Stockfish local no encontrado en {candidate} (se usará visión o heurística)")
            return
        try:
            self._engine = chess.engine.SimpleEngine.popen_uci(str(candidate))
            self._engine_path = str(candidate)
            self._log("info", "engine", f"Stockfish local inicializado: {candidate}")
        except Exception as exc:
            self._engine = None
            self._log("warn", "engine", f"No se pudo iniciar Stockfish local ({candidate}): {exc}")

    def _cancel_background_tasks(self) -> None:
        for task_attr in ("_verify_timeout_task", "_auto_reply_task", "_autoplay_task"):
            task = getattr(self, task_attr, None)
            if task and not task.done():
                task.cancel()
            setattr(self, task_attr, None)

    def _spectator_heartbeat_info(self) -> dict[str, Any]:
        estado, resultado = board_status_and_result(self.board)
        return {
            "id_partida": self.id_partida,
            "pc": self.current_turn_color(),
            "fen": self.board.fen(),
            "estado": estado,
            "resultado": resultado,
            "eval_cp": self.last_eval_cp,
            "mejor": "" if self.board.is_game_over() else self.last_best_move,
            "detalle": f"estado={self.state.value}",
        }

    # ------------------------------------------------------------------
    #  Utilidades de tablero y eventos
    # ------------------------------------------------------------------

    def current_turn_color(self) -> ColorSide:
        return "blancas" if self.board.turn == chess.WHITE else "negras"

    def is_robot_turn(self, side: Optional[ColorSide] = None) -> bool:
        turn = side or self.current_turn_color()
        if self.game_mode == "robot_vs_robot":
            return True
        if self.game_mode == "human_vs_robot_white":
            return turn == "blancas"
        if self.game_mode == "human_vs_robot_black":
            return turn == "negras"
        return False

    def _has_connected_vision(self) -> bool:
        return bool(self._vision_sockets["blancas"] or self._vision_sockets["negras"])

    def _log(self, level: str, source: str, message: str) -> dict[str, Any]:
        entry = {
            "ts": round(time.time(), 3),
            "level": level,
            "source": source,
            "message": message,
        }
        self.events.append(entry)
        log_fn = getattr(logger, level if level in ("info", "warning", "error", "debug") else "info")
        log_fn("[%s] %s", source, message)
        return entry

    def build_move_spec(self, uci: str) -> tuple[chess.Move, ChessMoveSpec]:
        """Valida `uci` contra `self.board` y construye un `ChessMoveSpec` completo."""
        uci_clean = uci.strip().lower()
        try:
            move = chess.Move.from_uci(uci_clean)
        except ValueError as exc:
            raise ValueError(f"Formato UCI inválido: {uci!r}") from exc

        if move not in self.board.legal_moves:
            raise ValueError(f"Jugada ilegal en la posición actual: {uci_clean}")

        piece_obj = self.board.piece_at(move.from_square)
        if piece_obj is None:
            raise ValueError(f"No hay pieza en {chess.square_name(move.from_square)}")

        color: ColorSide = "blancas" if self.board.turn == chess.WHITE else "negras"
        san = self.board.san(move)
        from_sq = chess.square_name(move.from_square)
        to_sq = chess.square_name(move.to_square)

        is_capture = self.board.is_capture(move)
        is_en_passant = self.board.is_en_passant(move)
        capture_sq: Optional[str] = None
        if is_en_passant:
            cap_square = chess.square(
                chess.square_file(move.to_square),
                chess.square_rank(move.from_square),
            )
            capture_sq = chess.square_name(cap_square)
        elif is_capture:
            capture_sq = to_sq

        is_castling = self.board.is_castling(move)
        rook_from: Optional[str] = None
        rook_to: Optional[str] = None
        if is_castling:
            rank = "1" if self.board.turn == chess.WHITE else "8"
            if self.board.is_kingside_castling(move):
                rook_from, rook_to = f"h{rank}", f"f{rank}"
            else:
                rook_from, rook_to = f"a{rank}", f"d{rank}"

        is_promotion = move.promotion is not None
        promotion_piece = chess.piece_symbol(move.promotion) if move.promotion else None
        promo_world_pos = self.cfg.arms[color].promo_source

        preview = self.board.copy(stack=False)
        preview.push(move)

        spec = ChessMoveSpec(
            uci=move.uci(),
            san=san,
            color=color,
            from_sq=from_sq,
            to_sq=to_sq,
            piece=piece_obj.symbol().upper(),
            is_capture=is_capture,
            capture_sq=capture_sq,
            is_castling=is_castling,
            rook_from=rook_from,
            rook_to=rook_to,
            is_en_passant=is_en_passant,
            is_promotion=is_promotion,
            promotion_piece=promotion_piece,
            promo_world_pos=promo_world_pos,
            resulting_fen=preview.fen(),
        )
        return move, spec

    # ------------------------------------------------------------------
    #  Gestión de WebSockets (Visión y Dashboard)
    # ------------------------------------------------------------------

    async def register_vision(self, raw_side: ColorSide, ws: WebSocket) -> ColorSide:
        side = self.resolve_vision_side(raw_side)
        self._vision_sockets[side].add(ws)
        vs = self._vision_state[side]
        vs.connected = True
        vs.last_seen_ts = time.time()
        self._log("info", f"vision_{side}", f"Nodo de visión '{side}' conectado por WebSocket")
        await self._send_ws_safe(
            ws,
            {
                "type": "sync_fen",
                "id_partida": self.id_partida,
                "fen": self.board.fen(),
                "turn": self.current_turn_color(),
                "state": self.state.value,
            },
        )
        await self.broadcast_dashboard()
        return side

    async def unregister_vision(self, raw_side: ColorSide, ws: WebSocket) -> None:
        removed_side: ColorSide = self.resolve_vision_side(raw_side)
        for s in ("blancas", "negras"):
            if ws in self._vision_sockets[s]:
                self._vision_sockets[s].discard(ws)
                removed_side = s  # type: ignore[assignment]
            self._vision_state[s].connected = bool(self._vision_sockets[s])
        self._log("warn", f"vision_{removed_side}", f"Nodo de visión '{removed_side}' desconectado")
        await self.broadcast_dashboard()

    def resolve_vision_side(self, raw_side: ColorSide) -> ColorSide:
        if not self.vision_swapped:
            return raw_side
        return "negras" if raw_side == "blancas" else "blancas"

    async def swap_vision(self) -> dict[str, Any]:
        """Intercambia la asignación de cámaras/visión entre Blancas y Negras en caliente."""
        self.vision_swapped = not self.vision_swapped
        self.cfg.vision_nodes["blancas"], self.cfg.vision_nodes["negras"] = (
            self.cfg.vision_nodes["negras"],
            self.cfg.vision_nodes["blancas"],
        )
        self._vision_sockets["blancas"], self._vision_sockets["negras"] = (
            self._vision_sockets["negras"],
            self._vision_sockets["blancas"],
        )
        self._vision_state["blancas"], self._vision_state["negras"] = (
            self._vision_state["negras"],
            self._vision_state["blancas"],
        )
        self._vision_state["blancas"].side = "blancas"
        self._vision_state["negras"].side = "negras"
        self._vision_state["blancas"].connected = bool(self._vision_sockets["blancas"])
        self._vision_state["negras"].connected = bool(self._vision_sockets["negras"])

        estado_txt = "INTERCAMBIADAS" if self.vision_swapped else "NORMAL"
        self._log(
            "info",
            "config",
            f"Cámaras/Visión alineadas -> {estado_txt} "
            f"(Blancas={self.cfg.vision_nodes['blancas'].esp32_cam_ip}, "
            f"Negras={self.cfg.vision_nodes['negras'].esp32_cam_ip})",
        )
        await self._broadcast_vision(
            {
                "type": "sync_fen",
                "id_partida": self.id_partida,
                "fen": self.board.fen(),
                "turn": self.current_turn_color(),
                "state": self.state.value,
            }
        )
        await self.broadcast_dashboard()
        return await self.get_snapshot()

    async def swap_arms(self) -> dict[str, Any]:
        """Intercambia qué brazo físico juega con Blancas vs Negras (conservando su cinemática)."""
        if self.state in (OrchestratorState.ARM_EXECUTING, OrchestratorState.ARM_RETRACTING):
            raise RuntimeError("No se pueden intercambiar brazos mientras hay un movimiento en curso.")
        st_w, st_b = await asyncio.gather(
            self.arms["blancas"].get_status(),
            self.arms["negras"].get_status(),
        )
        if st_w.moving or st_b.moving:
            raise RuntimeError("Espera a que ambos brazos terminen de moverse antes de intercambiarlos.")

        self.arms_swapped = not self.arms_swapped
        self.arms["blancas"], self.arms["negras"] = self.arms["negras"], self.arms["blancas"]
        self.arms["blancas"].color = "blancas"
        self.arms["negras"].color = "negras"

        self.cfg.arms["blancas"], self.cfg.arms["negras"] = (
            self.cfg.arms["negras"],
            self.cfg.arms["blancas"],
        )
        self.kinematics.profiles["blancas"], self.kinematics.profiles["negras"] = (
            self.kinematics.profiles["negras"],
            self.kinematics.profiles["blancas"],
        )

        estado_txt = "INTERCAMBIADOS" if self.arms_swapped else "NORMAL"
        self._log(
            "info",
            "config",
            f"Brazos alineados -> {estado_txt} "
            f"(Blancas={self.cfg.arms['blancas'].name}, Negras={self.cfg.arms['negras'].name})",
        )
        await self.broadcast_dashboard()
        return await self.get_snapshot()

    async def register_dashboard(self, ws: WebSocket) -> None:
        self._dashboard_sockets.add(ws)
        await self._send_ws_safe(ws, {"type": "snapshot", "data": await self.get_snapshot()})

    async def unregister_dashboard(self, ws: WebSocket) -> None:
        self._dashboard_sockets.discard(ws)

    async def _send_ws_safe(self, ws: WebSocket, payload: dict[str, Any]) -> bool:
        try:
            await ws.send_json(payload)
            return True
        except Exception:
            return False

    async def _broadcast_vision(self, payload: dict[str, Any], side: Optional[ColorSide] = None) -> None:
        sides: list[ColorSide] = [side] if side else ["blancas", "negras"]
        msg_type = payload.get("type")
        for s in sides:
            if msg_type == "pause_vision":
                self._vision_state[s].paused = True
            elif msg_type in ("resume_vision", "trigger_scan"):
                self._vision_state[s].paused = False
            stale: list[WebSocket] = []
            for ws in list(self._vision_sockets[s]):
                ok = await self._send_ws_safe(ws, payload)
                if not ok:
                    stale.append(ws)
            for ws in stale:
                self._vision_sockets[s].discard(ws)
            self._vision_state[s].connected = bool(self._vision_sockets[s])

    async def broadcast_dashboard(self, extra_message: Optional[dict[str, Any]] = None) -> None:
        if not self._dashboard_sockets:
            return
        snap_msg = {"type": "snapshot", "data": await self.get_snapshot()}
        stale: list[WebSocket] = []
        for ws in list(self._dashboard_sockets):
            ok = await self._send_ws_safe(ws, snap_msg)
            if ok and extra_message:
                ok = await self._send_ws_safe(ws, extra_message)
            if not ok:
                stale.append(ws)
        for ws in stale:
            self._dashboard_sockets.discard(ws)

    # ------------------------------------------------------------------
    #  Control de partida
    # ------------------------------------------------------------------

    async def start_game(self) -> dict[str, Any]:
        if self.state == OrchestratorState.EMERGENCY_HALT:
            raise RuntimeError("Parada de emergencia activa. Rearme antes de iniciar la partida.")
        if self.board.is_game_over():
            self.board = chess.Board()
            self.move_history.clear()
            self.id_partida = _bump_game_id(self.id_partida)

        self.state = OrchestratorState.WAIT_VISION
        self._expected_board_placement = None
        self._last_unverified_spec = None
        self._log("info", "game", f"Partida {self.id_partida} iniciada ({self.game_mode} / {self.board_mode})")

        if any(vs.paused for vs in self._vision_state.values()):
            await self._broadcast_vision({"type": "resume_vision", "reason": "game_started"})
        await self._broadcast_vision(
            {
                "type": "sync_fen",
                "id_partida": self.id_partida,
                "fen": self.board.fen(),
                "turn": self.current_turn_color(),
                "state": self.state.value,
            }
        )
        await self._broadcast_vision(
            {
                "type": "trigger_scan",
                "expected_fen": self.board.fen(),
                "reason": "game_started",
            }
        )
        self.spectator.emit_from_board(
            self.board,
            id_partida=self.id_partida,
            pc=self.current_turn_color(),
            tipo="HEARTBEAT",
            eval_cp=self.last_eval_cp,
            mejor=self.last_best_move,
            detalle="Partida iniciada",
        )
        # Si auto_play_on_start está activo (y no estamos en modo solo-visión), arranca bucle autónomo
        if (
            self.cfg.game.auto_play_on_start
            and not self.cfg.game.vision_driven_only
            and self.game_mode == "robot_vs_robot"
        ):
            self._start_autoplay_loop()
        else:
            # Modo coordinado por las interfaces de las laptops de visión:
            # Si la visión del turno ya envió una jugada IA válida para esta posición, ejecutarla;
            # si no, el servidor espera en WAIT_VISION a que la laptop del turno la envíe.
            turn = self.current_turn_color()
            cached_uci = self._vision_state[turn].best_move_uci
            if (
                self.is_robot_turn(turn)
                and cached_uci
                and self._vision_state[turn].best_move_for_fen == self.board.fen().split()[0]
            ):
                arm_st = await self.arms[turn].get_status()
                if arm_st.connected and arm_st.ready and not arm_st.moving:
                    self._log(
                        "info",
                        f"vision_{turn}",
                        f"Ejecutando jugada recibida de laptop visión {turn}: {cached_uci}",
                    )
                    self._schedule_vision_move(turn, cached_uci)
            else:
                self._log(
                    "info",
                    "game",
                    f"Esperando jugada desde la interfaz de Visión {turn} (WS /ws/vision/{turn}, TCP o HTTP)",
                )

        await self.broadcast_dashboard()
        return await self.get_snapshot()

    def _start_autoplay_loop(self) -> None:
        if self._autoplay_task and not self._autoplay_task.done():
            self._autoplay_task.cancel()

        async def _loop() -> None:
            delay_s = max(0.5, float(self.cfg.game.auto_play_turn_delay_s))
            self._log("info", "autoplay", "Modo autónomo Robot vs Robot iniciado")
            try:
                while (
                    self.game_mode == "robot_vs_robot"
                    and not self.board.is_game_over()
                    and self.state not in (OrchestratorState.IDLE, OrchestratorState.EMERGENCY_HALT, OrchestratorState.GAME_OVER)
                ):
                    # Esperar breve ventana para que la cámara/visión del turno envíe best_move_uci
                    await asyncio.sleep(delay_s)
                    if (
                        self.game_mode != "robot_vs_robot"
                        or self.board.is_game_over()
                        or self.state in (OrchestratorState.IDLE, OrchestratorState.EMERGENCY_HALT, OrchestratorState.GAME_OVER)
                    ):
                        break

                    # Si aún está en VERIFY_BOARD, esperar hasta que termine la verificación o el timeout
                    while self.state == OrchestratorState.VERIFY_BOARD:
                        await asyncio.sleep(0.3)

                    if self.state != OrchestratorState.WAIT_VISION:
                        await asyncio.sleep(0.5)
                        continue

                    turn = self.current_turn_color()
                    arm_st = await self.arms[turn].get_status()
                    if not arm_st.connected or not arm_st.ready:
                        self._log("warn", "autoplay", f"Esperando brazo {turn} conectado/listo...")
                        await asyncio.sleep(2.0)
                        continue

                    res = await self.trigger_engine_turn(execute_on_arm=True)
                    if not res.get("ok"):
                        self._log("error", "autoplay", f"Auto-play detenido por error en turno {turn}: {res.get('arm_result')}")
                        break
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self._log("error", "autoplay", f"Error en bucle autónomo: {exc}")

        self._autoplay_task = asyncio.create_task(_loop(), name="robot-vs-robot-autoplay")

    async def reset_game(self) -> dict[str, Any]:
        self._cancel_background_tasks()
        self.board = chess.Board()
        self.move_history.clear()
        self.last_eval_cp = 0
        self.last_best_move = ""
        self._expected_board_placement = None
        self._last_unverified_spec = None
        self.id_partida = _bump_game_id(self.id_partida)
        for vs in self._vision_state.values():
            vs.best_move_uci = None
            vs.best_move_for_fen = None
            vs.last_detected_uci = None

        if self.state != OrchestratorState.EMERGENCY_HALT:
            self.state = OrchestratorState.IDLE

        self._log("info", "game", f"Tablero reiniciado. Nueva partida: {self.id_partida}")
        await self._broadcast_vision(
            {
                "type": "reset_game",
                "id_partida": self.id_partida,
                "fen": self.board.fen(),
                "turn": self.current_turn_color(),
                "state": self.state.value,
            }
        )
        await self._broadcast_vision(
            {
                "type": "sync_fen",
                "id_partida": self.id_partida,
                "fen": self.board.fen(),
                "turn": self.current_turn_color(),
                "state": self.state.value,
                "reset": True,
            }
        )
        await self._broadcast_vision({"type": "pause_vision", "reason": "game_reset"})
        self.spectator.emit_from_board(
            self.board,
            id_partida=self.id_partida,
            pc="blancas",
            tipo="HEARTBEAT",
            eval_cp=0,
            mejor="",
            detalle=f"Nueva partida {self.id_partida}",
        )
        await self.broadcast_dashboard()
        return await self.get_snapshot()

    async def set_demo_mode(self, enabled: bool, start_now: bool = False) -> dict[str, Any]:
        """Alterna entre Modo Demo Autónomo (Stockfish alternando ambos brazos) y Modo Real (Solo-Visión)."""
        if enabled:
            self.cfg.game.vision_driven_only = False
            self.cfg.game.auto_play_on_start = True
            self.cfg.game.strict_verify = False
            self.cfg.game.auto_play_turn_delay_s = 1.5
            self.verify_after_arm_move = False
            self.game_mode = "robot_vs_robot"
            self._log(
                "info",
                "config",
                "MODO DEMO AUTÓNOMO ACTIVADO: el servidor alternará jugadas Stockfish entre Blancas y Negras",
            )
            if start_now:
                await self.reset_game()
                return await self.start_game()
        else:
            self._cancel_background_tasks()
            self.cfg.game.vision_driven_only = True
            self.cfg.game.auto_play_on_start = False
            self.cfg.game.strict_verify = True
            self.verify_after_arm_move = True
            self._log(
                "info",
                "config",
                "MODO REAL ACTIVADO: coordinado por laptops de visión + verificación estricta de cámara",
            )
        await self.broadcast_dashboard()
        return await self.get_snapshot()

    async def update_mode(self, req: GameModeRequest) -> dict[str, Any]:
        if req.board_mode is not None:
            self.board_mode = req.board_mode
        if req.game_mode is not None:
            self.game_mode = req.game_mode
            if self.game_mode != "robot_vs_robot" and self._autoplay_task and not self._autoplay_task.done():
                self._autoplay_task.cancel()
        if req.verify_after_arm_move is not None:
            self.verify_after_arm_move = req.verify_after_arm_move
        self._log(
            "info",
            "config",
            f"Modo actualizado: board_mode={self.board_mode}, game_mode={self.game_mode}, verify={self.verify_after_arm_move}",
        )
        await self.broadcast_dashboard()
        return await self.get_snapshot()

    # ------------------------------------------------------------------
    #  Observaciones de Visión
    # ------------------------------------------------------------------

    def _infer_move_from_fen(self, observed_fen: str) -> Optional[chess.Move]:
        obs_placement = observed_fen.strip().split()[0]
        if obs_placement == self.board.fen().split()[0]:
            return None
        matches: list[chess.Move] = []
        for mv in self.board.legal_moves:
            bcopy = self.board.copy(stack=False)
            bcopy.push(mv)
            if bcopy.fen().split()[0] == obs_placement:
                matches.append(mv)
        if len(matches) == 1:
            return matches[0]
        return None

    def _verify_move_squares(self, obs_placement: str, spec: Optional[ChessMoveSpec]) -> tuple[bool, str]:
        """Verifica en la lectura de la cámara si la ficha realmente salió de from_sq y llegó a to_sq."""
        expected = self._expected_board_placement or self.board.fen().split()[0]
        if obs_placement == expected:
            return True, "FEN completa coincide 100%"
        if spec is None:
            return False, f"FEN distinta (esperado={expected}, cámara={obs_placement})"
        try:
            cam_board = chess.Board(f"{obs_placement} w - - 0 1")
        except ValueError:
            return False, f"FEN de cámara inválida: {obs_placement}"

        from_sq = chess.parse_square(spec.from_sq)
        to_sq = chess.parse_square(spec.to_sq)
        want_color = chess.WHITE if spec.color == "blancas" else chess.BLACK

        p_from = cam_board.piece_at(from_sq)
        p_to = cam_board.piece_at(to_sq)
        if p_from is not None:
            return False, f"casilla origen {spec.from_sq} sigue ocupada ({p_from.symbol()})"
        if p_to is None:
            return False, f"casilla destino {spec.to_sq} sigue vacía"
        if p_to.color != want_color:
            return False, f"casilla destino {spec.to_sq} tiene pieza de otro color ({p_to.symbol()})"
        if spec.is_castling and spec.rook_from and spec.rook_to:
            if cam_board.piece_at(chess.parse_square(spec.rook_from)) is not None:
                return False, f"torre de enroque sigue en {spec.rook_from}"
            p_rt = cam_board.piece_at(chess.parse_square(spec.rook_to))
            if p_rt is None or p_rt.color != want_color:
                return False, f"torre de enroque no llegó a {spec.rook_to}"
        if spec.is_en_passant and spec.capture_sq:
            if cam_board.piece_at(chess.parse_square(spec.capture_sq)) is not None:
                return False, f"peón capturado al paso sigue en {spec.capture_sq}"
        return True, f"casillas {spec.from_sq}->vacía y {spec.to_sq}->{p_to.symbol()} confirmadas"

    def _start_verify_timeout(self) -> None:
        if self._verify_timeout_task and not self._verify_timeout_task.done():
            self._verify_timeout_task.cancel()
        timeout_s = max(1.0, float(self.cfg.game.verify_timeout_s))

        async def _watcher() -> None:
            try:
                await asyncio.sleep(timeout_s)
                if self.state == OrchestratorState.VERIFY_BOARD:
                    spec = self._last_unverified_spec
                    self._expected_board_placement = None
                    self._last_unverified_spec = None

                    if self.cfg.game.strict_verify and spec is not None:
                        # BLOQUEO ESTRICTO: la cámara NO confirmó que la ficha se movió.
                        # Revertimos la jugada no ejecutada y detenemos el autoplay para que
                        # el otro brazo NO inicie sobre un tablero inconsistente.
                        if self.board.move_stack:
                            self.board.pop()
                        if self.move_history and self.move_history[-1].get("uci") == spec.uci:
                            self.move_history.pop()
                        if self._autoplay_task and not self._autoplay_task.done():
                            self._autoplay_task.cancel()
                        self.state = OrchestratorState.IDLE
                        msg = (
                            f"BLOQUEADO: tras {timeout_s:.0f}s ninguna cámara confirmó que la ficha "
                            f"{spec.from_sq}->{spec.to_sq} ({spec.color}) se movió físicamente. "
                            f"Jugada revertida; el otro brazo NO iniciará hasta verificar/reintentar."
                        )
                        self._log("error", "vision", msg)
                        await self._broadcast_vision(
                            {
                                "type": "sync_fen",
                                "id_partida": self.id_partida,
                                "fen": self.board.fen(),
                                "turn": self.current_turn_color(),
                                "state": self.state.value,
                            }
                        )
                        await self.broadcast_dashboard(
                            {"type": "alert", "level": "error", "message": msg}
                        )
                    else:
                        self._log(
                            "warn",
                            "vision",
                            f"Timeout ({timeout_s:.0f}s) esperando verificación de cámara; continuando en WAIT_VISION",
                        )
                        self.state = OrchestratorState.WAIT_VISION
                        await self.broadcast_dashboard()
            except asyncio.CancelledError:
                pass

        self._verify_timeout_task = asyncio.create_task(_watcher(), name="verify-board-timeout")

    async def handle_vision_observation(self, obs: VisionObservation) -> dict[str, Any]:
        vs = self._vision_state[obs.side]
        vs.last_seen_ts = obs.ts or time.time()
        vs.camera_ok = obs.camera_ok
        vs.aruco_ok = obs.aruco_ok
        if obs.fps is not None:
            vs.fps = obs.fps
        if obs.confidence is not None:
            vs.confidence = obs.confidence
        if obs.eval_cp is not None:
            vs.eval_cp = obs.eval_cp
            self.last_eval_cp = obs.eval_cp
        if obs.best_move_uci:
            vs.best_move_uci = obs.best_move_uci.strip().lower()
            vs.best_move_for_fen = self.board.fen().split()[0]
            self.last_best_move = vs.best_move_uci
        if obs.fen:
            vs.last_fen = obs.fen
        if obs.detected_uci:
            vs.last_detected_uci = obs.detected_uci.strip().lower()

        if obs.type == "heartbeat":
            await self.broadcast_dashboard()
            return {"ok": True, "action": "heartbeat_ack", "state": self.state.value}

        if self.state in (
            OrchestratorState.EMERGENCY_HALT,
            OrchestratorState.GAME_OVER,
            OrchestratorState.ARM_EXECUTING,
            OrchestratorState.ARM_RETRACTING,
        ):
            return {"ok": True, "action": "ignored", "state": self.state.value}

        # 1. Fase de verificación post-movimiento de brazo
        if self.state == OrchestratorState.VERIFY_BOARD:
            expected = self._expected_board_placement or self.board.fen().split()[0]
            spec = self._last_unverified_spec
            ok_verify = False
            reason = ""
            if obs.detected_uci and spec is not None and obs.detected_uci.strip().lower() == spec.uci:
                ok_verify = True
                reason = f"jugada {spec.uci} detectada directamente por cámara ({obs.side})"
            elif obs.fen:
                got = obs.fen.strip().split()[0]
                ok_verify, reason = self._verify_move_squares(got, spec)
            else:
                return {"ok": False, "action": "verify_missing_fen", "state": self.state.value}

            if ok_verify:
                if self._verify_timeout_task and not self._verify_timeout_task.done():
                    self._verify_timeout_task.cancel()
                self._expected_board_placement = None
                self._last_unverified_spec = None
                self.state = (
                    OrchestratorState.GAME_OVER
                    if self.board.is_game_over()
                    else OrchestratorState.WAIT_VISION
                )
                self._log("info", f"vision_{obs.side}", f"Jugada verificada por cámara ({reason})")
                await self.broadcast_dashboard()
                if self.state == OrchestratorState.WAIT_VISION:
                    # Avisar a las 2 laptops de visión (tras devolver el ack) que el tablero quedó
                    # verificado y ya corresponde al siguiente turno.
                    next_turn = self.current_turn_color()
                    next_fen = self.board.fen()

                    async def _notify_next_turn() -> None:
                        await asyncio.sleep(0.05)
                        await self._broadcast_vision(
                            {
                                "type": "sync_fen",
                                "id_partida": self.id_partida,
                                "fen": next_fen,
                                "turn": next_turn,
                                "state": self.state.value,
                            }
                        )
                        await self._broadcast_vision(
                            {
                                "type": "trigger_scan",
                                "expected_fen": next_fen,
                                "reason": "verified_next_turn",
                            },
                            side=next_turn,
                        )

                    asyncio.create_task(_notify_next_turn(), name="notify-next-turn-vision")
                return {"ok": True, "action": "verified", "detail": reason, "state": self.state.value}

            got_fen = obs.fen.strip().split()[0] if obs.fen else ""
            self._log(
                "warn",
                f"vision_{obs.side}",
                f"Ficha aún no verificada en tablero: {reason} (esperado={expected}, cámara={got_fen})",
            )
            await self.broadcast_dashboard()
            return {
                "ok": False,
                "action": "verify_mismatch",
                "detail": reason,
                "expected": expected,
                "got": got_fen,
                "state": self.state.value,
            }

        # 2. En espera de jugada observada (WAIT_VISION o IDLE)
        candidate_uci: Optional[str] = obs.detected_uci.strip().lower() if obs.detected_uci else None
        if not candidate_uci and obs.fen:
            inferred = self._infer_move_from_fen(obs.fen)
            if inferred is not None:
                candidate_uci = inferred.uci()

        if not candidate_uci:
            # Si la partida está activa (WAIT_VISION) y la visión del color del turno
            # entregó `best_move_uci`, disparar el brazo automáticamente si está conectado.
            triggered = False
            turn = self.current_turn_color()
            if (
                self.state == OrchestratorState.WAIT_VISION
                and not self.board.is_game_over()
                and self.is_robot_turn(turn)
                and obs.side == turn
                and obs.best_move_uci
            ):
                arm_st = await self.arms[turn].get_status()
                if arm_st.connected and arm_st.ready and not arm_st.moving:
                    triggered = True
                    self._log(
                        "info",
                        f"vision_{obs.side}",
                        f"Jugada recibida desde laptop visión {obs.side} ({obs.best_move_uci}) -> disparando brazo {turn}",
                    )
                    self._schedule_vision_move(obs.side, obs.best_move_uci)
                else:
                    self._log(
                        "warn",
                        f"arm_{turn}",
                        f"Visión {turn} propone {obs.best_move_uci}, pero brazo {turn} no está conectado/listo",
                    )
            await self.broadcast_dashboard()
            return {
                "ok": True,
                "action": "auto_move_triggered" if triggered else "telemetry_updated",
                "state": self.state.value,
            }

        # Validar jugada detectada
        try:
            move, spec = self.build_move_spec(candidate_uci)
        except ValueError as exc:
            detail = f"Jugada ilegal detectada por visión ({obs.side}): {candidate_uci} ({exc})"
            self._log("error", f"vision_{obs.side}", detail)
            self.spectator.emit_from_board(
                self.board,
                id_partida=self.id_partida,
                pc=obs.side,
                tipo="ILEGAL",
                san="",
                eval_cp=self.last_eval_cp,
                mejor="",
                detalle=detail,
                estado_override="BLOQUEADO_ILEGAL",
            )
            await self.broadcast_dashboard(
                {"type": "alert", "level": "warning", "message": detail}
            )
            return {"ok": False, "action": "illegal_move", "detail": detail, "state": self.state.value}

        # Aplicar jugada observada al tablero oficial (sin mover el brazo que ya se movió físicamente)
        async with self._move_lock:
            self.board.push(move)
            self._record_move(spec, source=f"vision_{obs.side}")
            self._clear_stale_best_moves()

            game_over = self.board.is_game_over()
            self.state = OrchestratorState.GAME_OVER if game_over else OrchestratorState.WAIT_VISION

            self.spectator.emit_from_board(
                self.board,
                id_partida=self.id_partida,
                pc=spec.color,
                tipo="FIN_PARTIDA" if game_over else "LEGAL",
                san=spec.san,
                eval_cp=self.last_eval_cp,
                mejor="" if game_over else self.last_best_move,
                detalle=f"Jugada detectada por visión ({obs.side}): {spec.san}",
            )

            await self._broadcast_vision(
                {
                    "type": "sync_fen",
                    "id_partida": self.id_partida,
                    "fen": self.board.fen(),
                    "turn": self.current_turn_color(),
                    "last_uci": spec.uci,
                    "last_san": spec.san,
                    "state": self.state.value,
                }
            )
            await self.broadcast_dashboard()

        # Disparar respuesta automática del robot si ahora es turno del robot (Humano vs Robot)
        triggered_reply = False
        if (
            not self.board.is_game_over()
            and self.game_mode in ("human_vs_robot_white", "human_vs_robot_black")
            and self.is_robot_turn()
        ):
            triggered_reply = True
            self._schedule_auto_reply()

        return {
            "ok": True,
            "action": "move_accepted",
            "move": spec.model_dump(),
            "triggered_engine_reply": triggered_reply,
            "state": self.state.value,
        }

    def _schedule_vision_move(self, side: ColorSide, uci: str) -> None:
        """Ejecuta exclusivamente la jugada propuesta por la laptop de visión del bando activo."""
        if self._auto_reply_task and not self._auto_reply_task.done():
            return

        uci_clean = uci.strip().lower()

        async def _runner() -> None:
            try:
                if self.state != OrchestratorState.WAIT_VISION or self.current_turn_color() != side:
                    return
                await self.execute_manual_move(
                    uci_clean,
                    execute_on_arm=True,
                    source=f"vision_engine_{side}",
                    expected_color=side,
                )
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self._log("warn", f"vision_{side}", f"Jugada '{uci_clean}' de visión {side} ignorada: {exc}")

        self._auto_reply_task = asyncio.create_task(_runner(), name=f"vision-move-{side}")

    def _schedule_auto_reply(self) -> None:
        if self._auto_reply_task and not self._auto_reply_task.done():
            return

        async def _runner() -> None:
            try:
                await self.trigger_engine_turn()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self._log("error", "engine", f"Error en respuesta automática del robot: {exc}")

        self._auto_reply_task = asyncio.create_task(_runner(), name="robot-auto-reply")

    def _record_move(self, spec: ChessMoveSpec, source: str) -> None:
        self.move_history.append(
            {
                "ply": len(self.move_history) + 1,
                "uci": spec.uci,
                "san": spec.san,
                "color": spec.color,
                "is_capture": spec.is_capture,
                "is_castling": spec.is_castling,
                "is_en_passant": spec.is_en_passant,
                "is_promotion": spec.is_promotion,
                "fen": self.board.fen(),
                "source": source,
                "ts": round(time.time(), 3),
            }
        )

    def _clear_stale_best_moves(self) -> None:
        cur_placement = self.board.fen().split()[0]
        for vs in self._vision_state.values():
            if vs.best_move_for_fen != cur_placement:
                vs.best_move_uci = None

    # ------------------------------------------------------------------
    #  Ejecución de jugadas (Manual y Motor/IA)
    # ------------------------------------------------------------------

    def _needs_explicit_retract(self, color: ColorSide) -> bool:
        arm_cfg = self.cfg.arms[color]
        if arm_cfg.adapter == "flutter_http":
            return False  # FlutterHttpArmAdapter ya envía retirar=True en el paso final
        if arm_cfg.adapter == "esp32_ws" and arm_cfg.auto_home_after_move:
            return False  # Esp32WsArmAdapter ya envía home automáticamente
        if arm_cfg.adapter == "esp32_tcp" and arm_cfg.tcp_protocol == "raw_angles":
            return False  # Esp32TcpArmAdapter ya incluye retract_angles al final
        if arm_cfg.adapter == "esp32_serial":
            return False
        return True

    async def execute_manual_move(
        self,
        uci: str,
        execute_on_arm: bool = True,
        source: str = "manual",
        expected_color: Optional[ColorSide] = None,
    ) -> dict[str, Any]:
        if self.state == OrchestratorState.EMERGENCY_HALT:
            raise RuntimeError("Parada de emergencia activa. Rearme el sistema antes de mover.")
        if self.board.is_game_over():
            raise RuntimeError("La partida ya ha finalizado. Reinicie para jugar de nuevo.")

        async with self._move_lock:
            move, spec = self.build_move_spec(uci)
            if expected_color is not None and spec.color != expected_color:
                raise ValueError(
                    f"Color/turno incorrecto: {expected_color} no puede ejecutar jugada de {spec.color} ({spec.uci})"
                )
            arm_result_dict: Optional[dict[str, Any]] = None

            if execute_on_arm:
                # 1. Pausar AMBOS nodos de visión para evitar falsos positivos por el brazo
                await self._broadcast_vision(
                    {
                        "type": "pause_vision",
                        "reason": "arm_executing",
                        "active_arm": spec.color,
                        "uci": spec.uci,
                    }
                )

                # 2. Exclusión mutua estricta en tablero compartido
                lock_ctx = self._shared_board_lock if self.board_mode == "shared_board" else asyncio.Lock()
                async with lock_ctx:
                    other_side: ColorSide = "negras" if spec.color == "blancas" else "blancas"
                    if self.board_mode == "shared_board":
                        other_status = await self.arms[other_side].get_status()
                        if other_status.moving:
                            await self._broadcast_vision({"type": "resume_vision", "reason": "other_arm_busy"})
                            raise RuntimeError(
                                f"Exclusión mutua: el brazo {other_side} aún está en movimiento"
                            )

                    self.state = OrchestratorState.ARM_EXECUTING
                    self._log(
                        "info",
                        f"arm_{spec.color}",
                        f"Ejecutando {spec.san} ({spec.uci}) en brazo {spec.color}",
                    )
                    await self.broadcast_dashboard()

                    res = await self.arms[spec.color].execute_move(spec)
                    arm_result_dict = {
                        "ok": res.ok,
                        "message": res.message,
                        "steps_executed": res.steps_executed,
                    }
                    if not res.ok:
                        self._log("error", f"arm_{spec.color}", f"Fallo en brazo {spec.color}: {res.message}")
                        if self.state != OrchestratorState.EMERGENCY_HALT:
                            self.state = OrchestratorState.WAIT_VISION
                            await self._broadcast_vision({"type": "resume_vision", "reason": "arm_failed"})
                        await self.broadcast_dashboard()
                        return {
                            "ok": False,
                            "move": spec.model_dump(),
                            "arm_result": arm_result_dict,
                            "state": self.state.value,
                            "fen": self.board.fen(),
                        }

                    # 3. Retirar brazo si el adaptador no lo hizo automáticamente
                    if self._needs_explicit_retract(spec.color) and self.state != OrchestratorState.EMERGENCY_HALT:
                        self.state = OrchestratorState.ARM_RETRACTING
                        await self.broadcast_dashboard()
                        ret = await self.arms[spec.color].retract()
                        if not ret.ok:
                            self._log("warn", f"arm_{spec.color}", f"Advertencia al retirar brazo: {ret.message}")

            # Verificar si se activó E-STOP durante la ejecución
            if self.state == OrchestratorState.EMERGENCY_HALT:
                return {
                    "ok": False,
                    "move": spec.model_dump(),
                    "arm_result": arm_result_dict,
                    "state": self.state.value,
                    "fen": self.board.fen(),
                }

            # 4. Actualizar tablero oficial
            self.board.push(move)
            self._record_move(spec, source=source)
            self._clear_stale_best_moves()

            game_over = self.board.is_game_over()
            if game_over:
                self.state = OrchestratorState.GAME_OVER
                self._expected_board_placement = None
            elif execute_on_arm and self.verify_after_arm_move and self._has_connected_vision():
                self.state = OrchestratorState.VERIFY_BOARD
                self._expected_board_placement = self.board.fen().split()[0]
                self._last_unverified_spec = spec
                self._start_verify_timeout()
            else:
                self.state = OrchestratorState.WAIT_VISION
                self._expected_board_placement = None
                self._last_unverified_spec = None

            # 5. Sincronizar FEN y reactivar escaneo en los nodos de visión
            await self._broadcast_vision(
                {
                    "type": "sync_fen",
                    "id_partida": self.id_partida,
                    "fen": self.board.fen(),
                    "turn": self.current_turn_color(),
                    "last_uci": spec.uci,
                    "last_san": spec.san,
                    "state": self.state.value,
                }
            )
            if not game_over:
                await self._broadcast_vision(
                    {
                        "type": "trigger_scan",
                        "expected_fen": self.board.fen(),
                        "reason": "post_move_verify" if self.state == OrchestratorState.VERIFY_BOARD else "next_turn",
                    }
                )

            # 6. Emitir evento UDP a la PC espectadora
            self.spectator.emit_from_board(
                self.board,
                id_partida=self.id_partida,
                pc=spec.color,
                tipo="FIN_PARTIDA" if game_over else "LEGAL",
                san=spec.san,
                eval_cp=self.last_eval_cp,
                mejor="" if game_over else self.last_best_move,
                detalle=f"Jugada {spec.san} ({source})",
            )

            self._log("info", "game", f"Jugada aplicada: {spec.san} ({spec.uci}) -> estado={self.state.value}")
            await self.broadcast_dashboard()
            return {
                "ok": True,
                "move": spec.model_dump(),
                "arm_result": arm_result_dict,
                "state": self.state.value,
                "fen": self.board.fen(),
            }

    def _is_move_reachable_for_arm(self, side: ColorSide, mv: chess.Move) -> bool:
        """Comprueba si la jugada entra en el alcance geométrico del brazo (para brazos con IK centralizada)."""
        arm_cfg = self.cfg.arms[side]
        if arm_cfg.adapter != "esp32_tcp" or arm_cfg.tcp_protocol != "raw_angles":
            return True
        from kinematics.profiles import PlanarArmProfile

        prof = self.kinematics.get_profile(side)
        if not isinstance(prof, PlanarArmProfile):
            return True
        z_off = prof.z_clear_cm - prof.z_grip_cm
        for sq_idx in (mv.from_square, mv.to_square):
            sq = chess.square_name(sq_idx)
            if not self.kinematics.inverse_square(side, sq, z_offset_cm=0.0)["ok"]:
                return False
            if not self.kinematics.inverse_square(side, sq, z_offset_cm=z_off)["ok"]:
                return False
        return True

    async def _compute_best_move(self) -> tuple[str, str]:
        """Obtiene mejor jugada SOLO del bando activo (su propia visión, Stockfish local o heurística).

        Nunca usa sugerencias de la visión del bando contrario, garantizando que cada brazo
        mueva exclusivamente piezas de su propio color y dentro de su alcance físico.
        """
        active_side = self.current_turn_color()
        want_color = chess.WHITE if active_side == "blancas" else chess.BLACK
        cur_placement = self.board.fen().split()[0]

        def _is_valid_own_move(mv: chess.Move) -> bool:
            if mv not in self.board.legal_moves:
                return False
            p = self.board.piece_at(mv.from_square)
            return p is not None and p.color == want_color

        # 1. Priorizar sugerencia reciente EXCLUSIVAMENTE de la PC de visión del bando activo
        vs = self._vision_state[active_side]
        if vs.best_move_uci and vs.best_move_for_fen == cur_placement:
            try:
                mv = chess.Move.from_uci(vs.best_move_uci)
                if _is_valid_own_move(mv) and self._is_move_reachable_for_arm(active_side, mv):
                    return mv.uci(), f"vision_engine_{active_side}"
                if _is_valid_own_move(mv):
                    self._log(
                        "warn",
                        "engine",
                        f"Jugada {mv.uci()} de visión {active_side} fuera de alcance físico; buscando alternativa alcanzable",
                    )
            except ValueError:
                pass

        # 2. Respaldo Stockfish local (evaluando hasta 6 mejores líneas para elegir una alcanzable)
        if self._engine is not None:
            async with self._engine_lock:
                try:
                    board_copy = self.board.copy()
                    limit = chess.engine.Limit(time=float(self.cfg.game.stockfish_time_s))
                    infos = await asyncio.to_thread(
                        self._engine.analyse, board_copy, limit, multipv=6
                    )
                    if not isinstance(infos, list):
                        infos = [infos]
                    for idx, info in enumerate(infos):
                        pv = info.get("pv")
                        score = info.get("score")
                        if idx == 0 and score is not None:
                            cp = score.white().score(mate_score=10000)
                            if cp is not None:
                                self.last_eval_cp = int(cp)
                        if pv:
                            mv = pv[0]
                            if _is_valid_own_move(mv) and self._is_move_reachable_for_arm(active_side, mv):
                                self.last_best_move = mv.uci()
                                return mv.uci(), "local_stockfish"
                except Exception as exc:
                    self._log("warn", "engine", f"Fallo consultando Stockfish local: {exc}")

        # 3. Heurística determinista filtrada por alcance físico
        legal_moves = [mv for mv in self.board.legal_moves if _is_valid_own_move(mv)]
        reachable_moves = [mv for mv in legal_moves if self._is_move_reachable_for_arm(active_side, mv)]
        candidates = reachable_moves or legal_moves
        if not candidates:
            raise RuntimeError("No existen jugadas legales disponibles.")

        piece_val = {
            chess.PAWN: 1,
            chess.KNIGHT: 3,
            chess.BISHOP: 3,
            chess.ROOK: 5,
            chess.QUEEN: 9,
            chess.KING: 100,
        }
        center_squares = {chess.E4, chess.D4, chess.E5, chess.D5, chess.C4, chess.F4, chess.C5, chess.F5}

        def _score_move(mv: chess.Move) -> tuple[int, int, int, int]:
            b = self.board.copy(stack=False)
            b.push(mv)
            mate = 1 if b.is_checkmate() else 0
            cap_val = 0
            if self.board.is_capture(mv):
                captured = self.board.piece_at(mv.to_square)
                cap_val = piece_val.get(captured.piece_type, 1) if captured else 1
            check = 1 if b.is_check() else 0
            center = 1 if mv.to_square in center_squares else 0
            return (mate, cap_val, check, center)

        best_mv = max(candidates, key=_score_move)
        self.last_best_move = best_mv.uci()
        return best_mv.uci(), "fallback_heuristic"

    async def trigger_engine_turn(self, execute_on_arm: bool = True) -> dict[str, Any]:
        if self.state == OrchestratorState.EMERGENCY_HALT:
            raise RuntimeError("Parada de emergencia activa.")
        if self.board.is_game_over():
            raise RuntimeError("La partida ya ha finalizado.")

        self.state = OrchestratorState.ENGINE_THINKING
        await self.broadcast_dashboard()

        uci, engine_source = await self._compute_best_move()
        self._log("info", "engine", f"Motor ({engine_source}) eligió {uci} para {self.current_turn_color()}")
        result = await self.execute_manual_move(uci, execute_on_arm=execute_on_arm, source=engine_source)
        result["engine_source"] = engine_source
        return result

    # ------------------------------------------------------------------
    #  Control directo de brazos y E-STOP Global
    # ------------------------------------------------------------------

    async def retract_arm(self, color: ColorSide) -> dict[str, Any]:
        if self.state == OrchestratorState.EMERGENCY_HALT:
            raise RuntimeError("Parada de emergencia activa.")
        res = await self.arms[color].retract()
        self._log("info" if res.ok else "warn", f"arm_{color}", f"Retirar {color}: {res.message}")
        await self.broadcast_dashboard()
        return {"ok": res.ok, "message": res.message, "color": color}

    async def stop_arm(self, color: ColorSide) -> dict[str, Any]:
        await self.arms[color].stop()
        self._log("warn", f"arm_{color}", f"Parada enviada al brazo {color}")
        await self.broadcast_dashboard()
        return {"ok": True, "color": color}

    async def emergency_stop_all(self) -> dict[str, Any]:
        self._cancel_background_tasks()
        self.state = OrchestratorState.EMERGENCY_HALT
        await asyncio.gather(
            self.arms["blancas"].emergency_stop(),
            self.arms["negras"].emergency_stop(),
            return_exceptions=True,
        )
        await self._broadcast_vision({"type": "pause_vision", "reason": "emergency_stop"})
        self._log("error", "safety", "PARADA DE EMERGENCIA GLOBAL ACTIVADA EN AMBOS BRAZOS")
        await self.broadcast_dashboard(
            {
                "type": "alert",
                "level": "critical",
                "message": "PARADA DE EMERGENCIA GLOBAL ACTIVADA",
            }
        )
        return await self.get_snapshot()

    async def clear_emergency(self) -> dict[str, Any]:
        await asyncio.gather(
            self.arms["blancas"].clear_emergency(),
            self.arms["negras"].clear_emergency(),
            return_exceptions=True,
        )
        self.state = OrchestratorState.IDLE
        self._expected_board_placement = None
        await self._broadcast_vision({"type": "resume_vision", "reason": "emergency_cleared"})
        self._log("info", "safety", "Parada de emergencia rearmada -> estado IDLE")
        await self.broadcast_dashboard()
        return await self.get_snapshot()

    # ------------------------------------------------------------------
    #  Snapshot completo de estado
    # ------------------------------------------------------------------

    async def get_snapshot(self) -> dict[str, Any]:
        arm_w, arm_b = await asyncio.gather(
            self.arms["blancas"].get_status(),
            self.arms["negras"].get_status(),
        )
        estado, resultado = board_status_and_result(self.board)

        vision_summary: dict[str, Any] = {}
        for side in ("blancas", "negras"):
            vcfg = self.cfg.vision_nodes[side]
            vst = self._vision_state[side]
            vision_summary[side] = {
                "side": side,
                "pc_ip": vcfg.pc_ip,
                "esp32_cam_ip": vcfg.esp32_cam_ip,
                "capture_url": vcfg.capture_url,
                "connected": vst.connected,
                "ws_clients": len(self._vision_sockets[side]),
                "paused": vst.paused,
                "camera_ok": vst.camera_ok,
                "aruco_ok": vst.aruco_ok,
                "fps": vst.fps,
                "confidence": vst.confidence,
                "last_fen": vst.last_fen,
                "last_detected_uci": vst.last_detected_uci,
                "best_move_uci": vst.best_move_uci,
                "eval_cp": vst.eval_cp,
                "last_seen_ts": vst.last_seen_ts,
            }

        return {
            "id_partida": self.id_partida,
            "fen": self.board.fen(),
            "turn": self.current_turn_color(),
            "fullmove_number": self.board.fullmove_number,
            "is_check": self.board.is_check(),
            "is_game_over": self.board.is_game_over(),
            "board_estado": estado,
            "result": resultado,
            "state": self.state.value,
            "board_mode": self.board_mode,
            "game_mode": self.game_mode,
            "verify_after_arm_move": self.verify_after_arm_move,
            "vision_driven_only": self.cfg.game.vision_driven_only,
            "demo_mode": (not self.cfg.game.vision_driven_only) and self.cfg.game.auto_play_on_start,
            "arms_swapped": self.arms_swapped,
            "vision_swapped": self.vision_swapped,
            "stockfish_local_available": self._engine is not None,
            "eval_cp": self.last_eval_cp,
            "best_move": self.last_best_move,
            "move_history": list(self.move_history),
            "arms": {
                "blancas": arm_w.model_dump(),
                "negras": arm_b.model_dump(),
            },
            "vision": vision_summary,
            "spectator": self.spectator.status_dict(),
            "events": list(self.events),
        }
