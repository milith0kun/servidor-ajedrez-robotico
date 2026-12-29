# Servidor Central de Ajedrez Robótico (4 Nodos)

Orquestador centralizado en **FastAPI** para coordinar una partida de ajedrez robótico entre:
- **2 nodos de Visión por Computador** (`blancas` y `negras`, cada uno con su cámara `ESP32-CAM`) vía WebSocket (`/ws/vision/{color}`).
- **2 brazos robóticos heterogéneos** mediante adaptadores enchufables (`mock`, `flutter_http`, `esp32_ws`, `esp32_serial`, `esp32_tcp`).
- **Servicio unificado de Cinemática (FK/IK y mapa de alcance)** para ambos perfiles físicos (`brazo_app_planar` y `brazo_dh_6dof`).
- **Puente UDP hacia PC Espectadora** compatible con `entrega_v2/docs/PROTOCOLO_ESPECTADOR.md` (v1, puerto `45454/UDP`).
- **Dashboard Web 100% offline** (`web/index.html`, sin CDNs externos) servido directamente en `/`.

---

## Instalación

```bash
cd central_server
pip install -r requirements.txt
```

## Configuración (`config.yaml`)

Edita [`config.yaml`](config.yaml) antes de la partida real en el router WiFi 2.4 GHz:

- `game.board_mode`: `"shared_board"` (exclusión mutua estricta entre ambos brazos) o `"two_boards"`.
- `game.game_mode`: `"robot_vs_robot"`, `"human_vs_robot_white"`, `"human_vs_robot_black"` o `"manual"`.
- `arms.blancas.adapter` / `arms.negras.adapter`:
  - `"mock"` para pruebas sin hardware.
  - `"flutter_http"` para el Brazo 1 (app Android Flutter `:8080`).
  - `"esp32_ws"` o `"esp32_serial"` para el Brazo 2 (`BrazoRobotica` ESP32 + PCA9685).
  - `"esp32_tcp"` para ESP32 TCP (`raw_angles` o `protocolo_brazo`).
- `spectator.host` / `spectator.port`: IP unicast o broadcast de la PC espectadora (por defecto puerto `45454`).

## Arranque del servidor

```bash
uvicorn main:app --host 0.0.0.0 --port 8000
```

Luego abre el dashboard en el navegador:
- Local: `http://localhost:8000/`
- Desde otro dispositivo en la LAN: `http://<IP_DE_ESTA_PC>:8000/`

## Endpoints principales

### REST
| Método | Ruta | Descripción |
|---|---|---|
| `GET` | `/` | Dashboard web offline |
| `GET` | `/api/state` | Snapshot completo (FEN, turno, estado, 2 brazos, 2 nodos visión, eventos) |
| `POST` | `/api/game/start` | Inicia partida y dispara escaneo en nodos de visión |
| `POST` | `/api/game/reset` | Reinicia tablero e incrementa `id_partida` |
| `POST` | `/api/game/mode` | Cambia `board_mode`, `game_mode` o `verify_after_arm_move` |
| `POST` | `/api/move/manual` | Ejecuta jugada UCI validada con `python-chess` (`{"uci":"e2e4","execute_on_arm":true}`) |
| `POST` | `/api/game/step-engine` | Ejecuta 1 jugada autónoma (motor visión / Stockfish local / heurística + brazo) |
| `POST` | `/api/arms/{color}/retract` | Retira el brazo (`blancas` o `negras`) a pose de reposo |
| `POST` | `/api/arms/{color}/stop` | Detiene movimiento en curso de un brazo |
| `POST` | `/api/estop` | **Parada de emergencia global** inmediata en ambos brazos + pausa de visión |
| `POST` | `/api/estop/clear` | Rearma E-STOP y vuelve a `IDLE` |
| `POST` | `/api/vision/simulate` | Inyecta una `VisionObservation` por HTTP para pruebas sin cámaras |
| `POST` | `/api/kinematics/fk` | Cinemática directa (`angles -> x, y, z, phi`) |
| `POST` | `/api/kinematics/ik` | Cinemática inversa (`x, y, z, phi -> angles`) |
| `POST` | `/api/kinematics/ik-square` | Cinemática inversa directa para una casilla (`a1`..`h8`) |
| `GET` | `/api/kinematics/workspace/{color}` | Mapa de alcance de las 64 casillas |
| `GET` | `/api/network/check` | Ping HTTP a las 2 `ESP32-CAM` y estado en vivo de los 2 brazos |

### WebSockets
- `WS /ws/vision/{color}` (`blancas` | `negras`): recibe `VisionObservation` JSON y envía `sync_fen`, `pause_vision`, `resume_vision`, `trigger_scan`.
- `WS /ws/dashboard`: difunde en vivo `{"type":"snapshot","data":...}` y alertas críticas al navegador.

## Pruebas automatizadas

```bash
pytest -v
```
