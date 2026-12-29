"""Adaptador HTTP/JSON para Brazo 1 (App Flutter `brazo-robotico` en puerto 8080).

Protocolo documentado en `brazo-robotico/INTERFAZ_BRAZOS.md`:
  - GET  /estado
  - GET  /tablero
  - POST /jugada   {"desde": "e2", "hasta": "e4", "captura": false, "retirar": true, "esperar": true}
  - POST /ir       {"destino": "e4", "z": 5, "phi": -90}
  - POST /retirar  {"esperar": true}
  - POST /parar
  - POST /emergencia

Descompone automáticamente enroque, captura al paso y promoción en llamadas
secuenciales `/jugada` ya que la app Flutter ejecuta un movimiento de pieza por llamada.
"""
from __future__ import annotations

from typing import Any, Optional

import httpx

from adapters.base import ArmAdapter, MoveExecutionResult
from config import ArmConfigEntry
from core.protocol import ArmStatus, ChessMoveSpec, ColorSide
from kinematics.fk_ik_service import KinematicsHub


class FlutterHttpArmAdapter(ArmAdapter):
    def __init__(self, color: ColorSide, cfg: ArmConfigEntry, kinematics: KinematicsHub):
        super().__init__(color, cfg, kinematics)
        self._base_url = cfg.base_url.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {cfg.token}",
            "Content-Type": "application/json",
        }
        self._board_cache: Optional[dict[str, Any]] = None

    def _client(self, timeout_s: Optional[float] = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base_url,
            headers=self._headers,
            timeout=httpx.Timeout(timeout_s or self.cfg.timeout_s, connect=4.0),
        )

    async def connect(self) -> bool:
        try:
            async with self._client(timeout_s=5.0) as client:
                r = await client.get("/estado")
                if r.status_code == 200:
                    data = r.json()
                    self._connected = bool(data.get("conectado", False))
                    self._emergency = bool(data.get("emergencia", False))
                    self._moving = bool(data.get("moviendo", False))
                    if isinstance(data.get("angulos"), list) and len(data["angulos"]) == 6:
                        self._angles = [float(a) for a in data["angulos"]]
                    self._last_error = data.get("error")
                    tb = await client.get("/tablero")
                    if tb.status_code == 200:
                        self._board_cache = tb.json()
                    return self._connected
                self._last_error = f"HTTP {r.status_code}: {r.text}"
        except Exception as exc:
            self._connected = False
            self._last_error = f"Sin conexión con App Flutter ({self._base_url}): {exc}"
        return False

    async def get_status(self) -> ArmStatus:
        try:
            async with self._client(timeout_s=3.0) as client:
                r = await client.get("/estado")
                if r.status_code == 200:
                    d = r.json()
                    self._connected = bool(d.get("conectado", False))
                    self._emergency = bool(d.get("emergencia", False))
                    self._moving = bool(d.get("moviendo", False))
                    if isinstance(d.get("angulos"), list) and len(d["angulos"]) == 6:
                        self._angles = [float(a) for a in d["angulos"]]
                    self._last_error = d.get("error")
                    return ArmStatus(
                        color=self.color,
                        name=d.get("brazo") or self.cfg.name,
                        adapter=self.cfg.adapter,
                        kinematics_mode=self.cfg.kinematics_mode,
                        connected=self._connected,
                        ready=bool(d.get("listo", False)),
                        moving=self._moving,
                        emergency=self._emergency,
                        angles=[round(a, 1) for a in self._angles],
                        tip_cm=d.get("punta") or self._compute_tip_cm(),
                        last_error=self._last_error,
                        detail={"trabajo": d.get("trabajo"), "url": self._base_url},
                    )
                self._last_error = f"HTTP {r.status_code}"
        except Exception as exc:
            self._connected = False
            self._last_error = str(exc)
        return await super().get_status()

    async def _post_jugada(
        self,
        client: httpx.AsyncClient,
        desde: Any,
        hasta: Any,
        captura: bool = False,
        retirar: bool = True,
    ) -> tuple[bool, str]:
        payload = {
            "desde": desde,
            "hasta": hasta,
            "captura": captura,
            "retirar": retirar,
            "esperar": True,
        }
        r = await client.post("/jugada", json=payload)
        try:
            body = r.json()
        except Exception:
            body = {"error": r.text}
        if r.status_code == 200 and body.get("ok"):
            return True, "OK"
        msg = body.get("error") or f"HTTP {r.status_code}"
        self._last_error = msg
        return False, msg

    async def _get_discard_point(self, client: httpx.AsyncClient) -> Optional[dict[str, Any]]:
        if self._board_cache is None:
            tb = await client.get("/tablero")
            if tb.status_code == 200:
                self._board_cache = tb.json()
        if self._board_cache and isinstance(self._board_cache.get("descarte"), dict):
            d = self._board_cache["descarte"]
            return {"x": d["x"], "y": d["y"], "sistema": "brazo"}
        return None

    async def execute_move(self, move: ChessMoveSpec) -> MoveExecutionResult:
        if self._emergency:
            return MoveExecutionResult(False, "Parada de emergencia activa (rearme desde el teléfono)")

        async with self._lock:
            self._moving = True
            self._last_error = None
            steps = 0
            try:
                async with self._client(timeout_s=self.cfg.timeout_s) as client:
                    # 1. Enroque: mover Rey (sin retirar) y luego Torre (con retirar)
                    if move.is_castling and move.rook_from and move.rook_to:
                        ok, msg = await self._post_jugada(
                            client, move.from_sq, move.to_sq, captura=False, retirar=False
                        )
                        if not ok:
                            return MoveExecutionResult(False, f"Error moviendo Rey en enroque: {msg}")
                        steps += 1
                        ok, msg = await self._post_jugada(
                            client, move.rook_from, move.rook_to, captura=False, retirar=True
                        )
                        if not ok:
                            return MoveExecutionResult(False, f"Error moviendo Torre en enroque: {msg}")
                        steps += 1
                        return MoveExecutionResult(True, f"Enroque {move.san} completado", steps)

                    # 2. Captura al paso: retirar peón enemigo al descarte y luego mover peón propio
                    if move.is_en_passant and move.capture_sq:
                        discard = await self._get_discard_point(client)
                        if not discard:
                            return MoveExecutionResult(
                                False,
                                "Captura al paso requiere zona de descarte configurada en la app Flutter",
                            )
                        ok, msg = await self._post_jugada(
                            client, move.capture_sq, discard, captura=False, retirar=False
                        )
                        if not ok:
                            return MoveExecutionResult(False, f"Error retirando peón al paso: {msg}")
                        steps += 1
                        ok, msg = await self._post_jugada(
                            client, move.from_sq, move.to_sq, captura=False, retirar=True
                        )
                        if not ok:
                            return MoveExecutionResult(False, f"Error moviendo peón al paso: {msg}")
                        steps += 1
                        return MoveExecutionResult(True, f"Al paso {move.san} completado", steps)

                    # 3. Promoción: si hay captura retirar rival; sacar peón a descarte;
                    #    si hay promo_source traer pieza nueva, sino dejar peón y avisar.
                    if move.is_promotion:
                        discard = await self._get_discard_point(client)
                        if move.is_capture and discard:
                            ok, msg = await self._post_jugada(
                                client, move.to_sq, discard, captura=False, retirar=False
                            )
                            if not ok:
                                return MoveExecutionResult(False, f"Error capturando en promoción: {msg}")
                            steps += 1
                        if discard and self.cfg.promo_source and len(self.cfg.promo_source) >= 2:
                            ok, msg = await self._post_jugada(
                                client, move.from_sq, discard, captura=False, retirar=False
                            )
                            if not ok:
                                return MoveExecutionResult(False, f"Error retirando peón promovido: {msg}")
                            steps += 1
                            src = {
                                "x": self.cfg.promo_source[0],
                                "y": self.cfg.promo_source[1],
                                "sistema": "tablero",
                            }
                            ok, msg = await self._post_jugada(
                                client, src, move.to_sq, captura=False, retirar=True
                            )
                            if not ok:
                                return MoveExecutionResult(False, f"Error colocando pieza promovida: {msg}")
                            steps += 1
                            return MoveExecutionResult(True, f"Promoción {move.san} completada", steps)

                        # Sin reserva calibrada: coloca peón en destino y avisa para cambio manual
                        ok, msg = await self._post_jugada(
                            client, move.from_sq, move.to_sq, captura=False, retirar=True
                        )
                        if not ok:
                            return MoveExecutionResult(False, f"Error en promoción: {msg}")
                        return MoveExecutionResult(
                            True,
                            f"Promoción {move.san} ejecutada (reemplazar peón en {move.to_sq} por {move.promotion_piece})",
                            steps + 1,
                        )

                    # 4. Jugada normal o captura directa
                    ok, msg = await self._post_jugada(
                        client,
                        move.from_sq,
                        move.to_sq,
                        captura=move.is_capture,
                        retirar=True,
                    )
                    if not ok:
                        return MoveExecutionResult(False, msg)
                    return MoveExecutionResult(True, f"Jugada {move.san} completada", 1)
            except Exception as exc:
                self._last_error = str(exc)
                return MoveExecutionResult(False, f"Fallo de red con App Flutter: {exc}")
            finally:
                self._moving = False

    async def retract(self) -> MoveExecutionResult:
        async with self._lock:
            self._moving = True
            try:
                async with self._client(timeout_s=30.0) as client:
                    r = await client.post("/retirar", json={"esperar": True})
                    if r.status_code == 200:
                        return MoveExecutionResult(True, "Brazo 1 retirado a reposo")
                    return MoveExecutionResult(False, f"Error en /retirar: HTTP {r.status_code}")
            except Exception as exc:
                return MoveExecutionResult(False, str(exc))
            finally:
                self._moving = False

    async def stop(self) -> None:
        try:
            async with self._client(timeout_s=3.0) as client:
                await client.post("/parar", json={})
        except Exception:
            pass
        self._moving = False

    async def emergency_stop(self) -> None:
        self._emergency = True
        self._moving = False
        try:
            async with self._client(timeout_s=3.0) as client:
                await client.post("/emergencia", json={})
        except Exception:
            pass
