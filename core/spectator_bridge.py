"""Puente UDP compatible con `entrega_v2/docs/PROTOCOLO_ESPECTADOR.md` v1.

Emite datagramas JSON UTF-8 (un objeto por datagrama) hacia la PC espectadora
en el puerto 45454/UDP (unicast o broadcast) con latido periódico opcional.
"""
from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from typing import Any, Callable, Literal, Optional

import chess

from config import SpectatorSettings
from core.protocol import ColorSide

logger = logging.getLogger(__name__)

SpectatorEventType = Literal["LEGAL", "ILEGAL", "FIN_PARTIDA", "HEARTBEAT"]


def board_status_and_result(board: chess.Board) -> tuple[str, str]:
    """Deriva `(estado, resultado)` según el contrato v1 del protocolo espectador."""
    if board.is_checkmate():
        result = "1-0" if board.turn == chess.BLACK else "0-1"
        return "JAQUE_MATE", result
    if (
        board.is_stalemate()
        or board.is_insufficient_material()
        or board.can_claim_fifty_moves()
        or board.can_claim_threefold_repetition()
        or board.is_seventyfive_moves()
        or board.is_fivefold_repetition()
    ):
        return "TABLAS", "1/2-1/2"
    if board.is_check():
        return "JAQUE", "*"
    return "EN_JUEGO", "*"


class SpectatorBridge:
    """Emisor UDP unicast/broadcast para la PC espectadora (PROTOCOLO_ESPECTADOR v1)."""

    def __init__(self, cfg: SpectatorSettings):
        self.cfg = cfg
        self._sock: Optional[socket.socket] = None
        self._heartbeat_task: Optional[asyncio.Task[None]] = None
        self.packets_sent: int = 0
        self.last_payload: Optional[dict[str, Any]] = None
        self.last_error: Optional[str] = None

    def _ensure_socket(self) -> socket.socket:
        if self._sock is None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.setblocking(False)
            self._sock = sock
        return self._sock

    def build_payload(
        self,
        *,
        id_partida: str,
        pc: ColorSide,
        tipo: SpectatorEventType,
        san: str,
        fen: str,
        estado: str,
        resultado: str = "*",
        eval_cp: int = 0,
        mejor: str = "",
        detalle: str = "",
        ts: Optional[int] = None,
    ) -> dict[str, Any]:
        """Construye un payload que incluye todos los campos obligatorios v1."""
        return {
            "version": 1,
            "id_partida": str(id_partida),
            "pc": pc,
            "tipo": tipo,
            "san": san or "",
            "fen": fen,
            "estado": estado,
            "resultado": resultado or "*",
            "eval_cp": int(eval_cp),
            "mejor": mejor or "",
            "ts": int(ts if ts is not None else time.time()),
            "detalle": detalle or "",
        }

    def emit(
        self,
        *,
        id_partida: str,
        pc: ColorSide,
        tipo: SpectatorEventType,
        san: str,
        fen: str,
        estado: str,
        resultado: str = "*",
        eval_cp: int = 0,
        mejor: str = "",
        detalle: str = "",
        ts: Optional[int] = None,
    ) -> dict[str, Any]:
        """Serializa y envía un datagrama UDP UTF-8. Nunca lanza excepciones al caller."""
        payload = self.build_payload(
            id_partida=id_partida,
            pc=pc,
            tipo=tipo,
            san=san,
            fen=fen,
            estado=estado,
            resultado=resultado,
            eval_cp=eval_cp,
            mejor=mejor,
            detalle=detalle,
            ts=ts,
        )
        self.last_payload = payload
        if not self.cfg.enabled:
            return payload
        try:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            sock = self._ensure_socket()
            sock.sendto(raw, (self.cfg.host, self.cfg.port))
            self.packets_sent += 1
            self.last_error = None
        except Exception as exc:
            self.last_error = str(exc)
            logger.debug("Error enviando UDP espectador (%s:%s): %s", self.cfg.host, self.cfg.port, exc)
        return payload

    def emit_from_board(
        self,
        board: chess.Board,
        *,
        id_partida: str,
        pc: ColorSide,
        tipo: SpectatorEventType,
        san: str = "",
        eval_cp: int = 0,
        mejor: str = "",
        detalle: str = "",
        estado_override: Optional[str] = None,
        resultado_override: Optional[str] = None,
    ) -> dict[str, Any]:
        estado, resultado = board_status_and_result(board)
        if estado_override:
            estado = estado_override
        if resultado_override:
            resultado = resultado_override
        if tipo == "FIN_PARTIDA":
            mejor = ""
        return self.emit(
            id_partida=id_partida,
            pc=pc,
            tipo=tipo,
            san=san,
            fen=board.fen(),
            estado=estado,
            resultado=resultado,
            eval_cp=eval_cp,
            mejor=mejor,
            detalle=detalle,
        )

    def start_heartbeat(self, provider: Callable[[], dict[str, Any]]) -> None:
        """Inicia la tarea asíncrona periódica de HEARTBEAT cada `heartbeat_interval_s`."""
        if not self.cfg.enabled or self.cfg.heartbeat_interval_s <= 0:
            return
        if self._heartbeat_task and not self._heartbeat_task.done():
            return

        async def _loop() -> None:
            interval = max(1.0, float(self.cfg.heartbeat_interval_s))
            while True:
                try:
                    await asyncio.sleep(interval)
                    info = provider()
                    self.emit(
                        id_partida=info["id_partida"],
                        pc=info["pc"],
                        tipo="HEARTBEAT",
                        san="",
                        fen=info["fen"],
                        estado=info["estado"],
                        resultado=info["resultado"],
                        eval_cp=info.get("eval_cp", 0),
                        mejor=info.get("mejor", ""),
                        detalle=info.get("detalle", ""),
                    )
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    self.last_error = str(exc)
                    logger.debug("Error en heartbeat de espectador: %s", exc)

        self._heartbeat_task = asyncio.create_task(_loop(), name="spectator-heartbeat")

    async def stop_heartbeat(self) -> None:
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
        self._heartbeat_task = None

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def status_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.cfg.enabled,
            "host": self.cfg.host,
            "port": self.cfg.port,
            "heartbeat_interval_s": self.cfg.heartbeat_interval_s,
            "packets_sent": self.packets_sent,
            "last_error": self.last_error,
        }
