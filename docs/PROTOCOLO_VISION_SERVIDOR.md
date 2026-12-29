# Protocolo de Conexión: Grupos de Visión (`entrega_v2`) ↔ Servidor Central

Este documento define el contrato exacto para que los **2 grupos de Visión por Computador** (Blancas y Negras) conecten sus interfaces al **Servidor Central de Ajedrez Robótico**.

- **Red WiFi (2.4 GHz):** `RoboticaCubiculo_2G`
- **IP del Servidor Central:** `192.168.0.191` · **Puerto:** `8000`
- **Dashboard en vivo:** `http://192.168.0.191:8000`
- **Cámaras ESP32-CAM:** Blancas `http://192.168.0.210/capture` · Negras `http://192.168.0.211/capture`

---

## Opción 1: WebSocket Bidireccional (Recomendada)

Permite al servidor **pausar las cámaras** mientras un brazo cruza el tablero y pedir confirmación (`trigger_scan`) cuando el brazo se retira.

- **Grupo Blancas:** `ws://192.168.0.191:8000/ws/vision/blancas`
- **Grupo Negras:** `ws://192.168.0.191:8000/ws/vision/negras`

### A. Mensajes que envía **Visión → Servidor** (JSON UTF-8)

#### 1) Observación del tablero / jugada detectada (`board_observation`)
Enviar cada vez que la cámara detecta un tablero estable tras un movimiento (o cuando el servidor envía `trigger_scan`):

```json
{
  "type": "board_observation",
  "side": "blancas",
  "fen": "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1",
  "detected_uci": "e2e4",
  "best_move_uci": "e7e5",
  "eval_cp": 28,
  "confidence": 0.96,
  "camera_ok": true,
  "aruco_ok": true,
  "fps": 4.5
}
```

| Campo | Tipo | Obligatorio | Descripción |
|---|---|---|---|
| `type` | `"board_observation"` \| `"heartbeat"` | Sí | Tipo de mensaje |
| `side` | `"blancas"` \| `"negras"` | Sí | Color del grupo que envía |
| `fen` | `string` | Recomendado | FEN leído por visión (si se omite `detected_uci`, el servidor infiere la jugada legal desde el FEN) |
| `detected_uci` | `string` \| `null` | Opcional | Jugada física detectada en formato UCI (`"e2e4"`, `"e1g1"`, `"e7e8q"`) |
| `best_move_uci` | `string` \| `null` | Opcional | Mejor respuesta calculada por su Stockfish para el turno actual (si no la envían, el servidor usa su Stockfish de respaldo) |
| `eval_cp` | `int` \| `null` | Opcional | Evaluación en centipeones |
| `confidence` | `float` \| `null` | Opcional | Confianza promedio de clasificación (`0.0` a `1.0`) |
| `camera_ok` | `bool` | Opcional (`true`) | Estado de la ESP32-CAM |
| `aruco_ok` | `bool` | Opcional (`true`) | Si detectó correctamente las 4 esquinas ArUco |
| `fps` | `float` \| `null` | Opcional | Tasa de captura actual |

#### 2) Latido de conexión (`heartbeat`) — cada 5–10 segundos
```json
{
  "type": "heartbeat",
  "side": "blancas",
  "camera_ok": true,
  "aruco_ok": true,
  "fps": 5.0
}
```

---

### B. Mensajes que envía **Servidor → Visión** (JSON UTF-8)

| `type` | Ejemplo | Qué debe hacer la interfaz de visión |
|---|---|---|
| `sync_fen` | `{"type":"sync_fen","id_partida":"P1","fen":"...","turn":"blancas","state":"WAIT_VISION"}` | Sincronizar su `ArbitroAjedrez` local con el `fen` oficial del servidor |
| `pause_vision` | `{"type":"pause_vision","reason":"arm_executing","color":"blancas"}` | **Pausar detección de cambios** mientras el brazo cruza el tablero (evita falsos positivos) |
| `resume_vision` | `{"type":"resume_vision"}` | Reanudar detección normal |
| `trigger_scan` | `{"type":"trigger_scan","expected_fen":"...","turn":"negras"}` | El brazo ya se retiró: capturar 1 foto estable y responder con `board_observation` |
| `ack` | `{"type":"ack","ok":true,"action":"verified","state":"WAIT_VISION"}` | Confirmación del servidor a cada mensaje enviado por visión (`verified`, `verify_mismatch`, `illegal_move`, `heartbeat_ack`, etc.) |
| `error` | `{"type":"error","detail":"..."}` | Payload JSON inválido |

---

## Opción 2: HTTP REST Simple (Alternativa rápida con `requests`)

Si alguna interfaz de visión prefiere hacer llamadas HTTP puntuales sin abrir WebSocket:

| Acción | Método y URL | Body JSON |
|---|---|---|
| **Consultar estado oficial (FEN, turno, brazos)** | `GET http://192.168.0.191:8000/api/state` | *(vacío)* |
| **Enviar jugada para que la ejecute el brazo del turno** | `POST http://192.168.0.191:8000/api/move/manual` | `{"uci": "e2e4", "execute_on_arm": true}` |
| **Enviar observación de cámara / verificación FEN** | `POST http://192.168.0.191:8000/api/vision/simulate` | Mismo JSON de `board_observation` arriba |
| **Disparar jugada del motor + brazo activo** | `POST http://192.168.0.191:8000/api/game/step-engine` | *(vacío)* |
| **Retirar un brazo (despejar cámara)** | `POST http://192.168.0.191:8000/api/arms/blancas/retract` *(o `negras`)* | *(vacío)* |
| **Parada de emergencia global** | `POST http://192.168.0.191:8000/api/estop` | *(vacío)* |

---

## Código Python listo para copiar y pegar en `entrega_v2`

### Ejemplo A — Cliente rápido por HTTP (`requests`)
```python
import requests

SERVER = "http://192.168.0.191:8000"

# 1. Mandar una jugada decidida por Stockfish para que la ejecute el brazo del turno:
r = requests.post(f"{SERVER}/api/move/manual", json={"uci": "e2e4", "execute_on_arm": True}, timeout=60)
print(r.status_code, r.json())

# 2. Mandar una observación leída por la cámara:
obs = {
    "type": "board_observation",
    "side": "blancas",  # o "negras"
    "fen": "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1",
    "detected_uci": "e2e4",
    "best_move_uci": "e7e5",
    "confidence": 0.95,
    "camera_ok": True,
    "aruco_ok": True,
}
r = requests.post(f"{SERVER}/api/vision/simulate", json=obs, timeout=5)
print(r.status_code, r.json())
```

### Ejemplo B — Cliente WebSocket completo (`pip install websockets`)
```python
import asyncio, json, websockets

SIDE = "blancas"  # cambiar a "negras" en el otro grupo
WS_URL = f"ws://192.168.0.191:8000/ws/vision/{SIDE}"

async def run_vision_client():
    async with websockets.connect(WS_URL) as ws:
        # Enviar heartbeat inicial
        await ws.send(json.dumps({"type": "heartbeat", "side": SIDE, "camera_ok": True, "aruco_ok": True}))

        async for raw in ws:
            msg = json.loads(raw)
            t = msg.get("type")
            if t == "pause_vision":
                print("Pausar cámara: brazo en movimiento")
            elif t == "resume_vision":
                print("Reanudar cámara")
            elif t == "sync_fen":
                print("FEN oficial del servidor:", msg["fen"], "| turno:", msg["turn"])
            elif t == "trigger_scan":
                print("Brazo retirado -> tomar foto y enviar board_observation")
                # await ws.send(json.dumps({...}))

asyncio.run(run_vision_client())
```
