"""Puente TCP nativo compatible con `entrega_v2/src/canal_brazo.py` (PROTOCOLO_BRAZO v1.1).

Permite que las 2 PCs de visión (`entrega_v2`) se conecten SIN modificar su interfaz:
  - Visión Blancas -> TCP 192.168.0.191:5001 (MODO POSICIONES)
  - Visión Negras  -> TCP 192.168.0.191:5002 (MODO POSICIONES)

Secuencia exacta de `canal_brazo.py`:
  1. Cliente -> `MODO POSICIONES`   | Servidor -> `OK MODO POSICIONES`
  2. Cliente -> `JUGADA PE2:E4`     | Servidor -> `OK JUGADA`
  3. Cliente -> `EJECUTAR`          | Servidor -> `OK EJECUTAR` -> ejecuta en el brazo -> `DONE`
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Optional

from core.protocol import ColorSide

if TYPE_CHECKING:
    from core.orchestrator import ChessOrchestrator

logger = logging.getLogger("central_server.tcp_vision_bridge")

_SEG_RE = re.compile(
    r"^[PTCADR]?([A-H][1-8]):(CEM|[A-H][1-8])(?:=(DAMA|TORRE|ALFIL|CABALLO))?$",
    re.IGNORECASE,
)
_PROMO_MAP = {"DAMA": "q", "TORRE": "r", "ALFIL": "b", "CABALLO": "n"}


def parse_jugada_to_uci(line: str) -> Optional[str]:
    """Convierte `JUGADA PE2:E4`, `JUGADA PA4:CEM,PB2:A4`, `JUGADA RE1:G1,TH1:F1` a UCI."""
    text = line.strip()
    if not text.upper().startswith("JUGADA "):
        return None
    body = text[7:].strip()
    segments = [s.strip() for s in body.split(",") if s.strip()]
    if not segments:
        return None

    # Busca el primer segmento cuyo destino es una casilla válida del tablero (no CEM)
    for seg in segments:
        m = _SEG_RE.match(seg)
        if not m:
            continue
        orig, dest, promo = m.group(1).lower(), m.group(2).upper(), m.group(3)
        if dest == "CEM":
            continue
        uci = orig + dest.lower()
        if promo:
            uci += _PROMO_MAP.get(promo.upper(), "q")
        return uci
    return None


class TcpVisionBridge:
    """Escucha en dos puertos TCP (Blancas y Negras) para recibir órdenes directas de `entrega_v2`."""

    def __init__(
        self,
        orchestrator: ChessOrchestrator,
        host: str = "0.0.0.0",
        port_blancas: int = 5001,
        port_negras: int = 5002,
    ):
        self.orchestrator = orchestrator
        self.host = host
        self.ports: dict[ColorSide, int] = {
            "blancas": port_blancas,
            "negras": port_negras,
        }
        self._servers: list[asyncio.AbstractServer] = []

    async def start(self) -> None:
        for side, port in self.ports.items():
            try:
                srv = await asyncio.start_server(
                    lambda r, w, s=side: self._handle_client(s, r, w),
                    host=self.host,
                    port=port,
                )
                self._servers.append(srv)
                logger.info("[TCP-Bridge] Escuchando Visión %s en %s:%d", side, self.host, port)
            except OSError as exc:
                logger.warning("[TCP-Bridge] No se pudo abrir puerto %d (%s): %s", port, side, exc)

    async def stop(self) -> None:
        for srv in self._servers:
            srv.close()
            await srv.wait_closed()
        self._servers.clear()

    async def _handle_client(
        self,
        side: ColorSide,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername")
        logger.info("[TCP-Bridge %s] Cliente conectado desde %s", side, peer)
        pending_uci: Optional[str] = None
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                upper = line.upper()

                if upper == "PING":
                    writer.write(b"PONG\n")
                    await writer.drain()
                elif upper.startswith("MODO "):
                    modo = upper.split(None, 1)[1].strip()
                    writer.write(f"OK MODO {modo}\n".encode("ascii"))
                    await writer.drain()
                elif upper.startswith("JUGADA "):
                    uci = parse_jugada_to_uci(line)
                    if not uci:
                        writer.write(b"ERR RUTA formato JUGADA invalido\n")
                        await writer.drain()
                        continue
                    pending_uci = uci
                    writer.write(b"OK JUGADA\n")
                    await writer.drain()
                elif upper == "EJECUTAR":
                    if not pending_uci:
                        writer.write(b"ERR EJECUTAR no hay jugada pendiente\n")
                        await writer.drain()
                        continue
                    uci_to_run = pending_uci
                    pending_uci = None
                    writer.write(b"OK EJECUTAR\n")
                    await writer.drain()
                    try:
                        effective_side = self.orchestrator.resolve_vision_side(side)
                        res = await self.orchestrator.execute_manual_move(
                            uci_to_run,
                            execute_on_arm=True,
                            source=f"vision_tcp_{effective_side}",
                            expected_color=effective_side,
                        )
                        if res.get("ok"):
                            writer.write(b"DONE\n")
                        else:
                            msg = str(res.get("error", "fallo ejecucion")).replace("\n", " ")[:120]
                            writer.write(f"ERR EJECUTAR {msg}\n".encode("utf-8"))
                    except Exception as exc:
                        msg = str(exc).replace("\n", " ")[:120]
                        writer.write(f"ERR EJECUTAR {msg}\n".encode("utf-8"))
                    await writer.drain()
                else:
                    writer.write(b"ERR comando no soportado\n")
                    await writer.drain()
        except Exception as exc:
            logger.debug("[TCP-Bridge %s] Desconexión (%s): %s", side, peer, exc)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            logger.info("[TCP-Bridge %s] Cliente desconectado %s", side, peer)
