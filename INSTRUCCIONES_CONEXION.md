# Instrucciones Oficiales de Conexión — Servidor Central de Ajedrez Robótico

> **Documento único y actualizado para los 4 grupos** (Visión Blancas, Visión Negras, Brazo Blancas, Brazo Negras).

## 1. Datos de Red Común (2.4 GHz)

- **SSID WiFi:** `RoboticaCubiculo_2G` *(2.4 GHz obligatorio para ESP32 / ESP32-CAM)*
- **Gateway / Máscara:** `192.168.0.1` / `255.255.255.0`
- **IP del Servidor Central:** **`192.168.0.191`**
- **Dashboard / Monitor en vivo:** `http://192.168.0.191:8000`
- **Documentación interactiva API (Swagger):** `http://192.168.0.191:8000/docs`

| Equipo | Dirección | Puerto / Endpoint | Estado |
|---|---|---|---|
| **Servidor Central** | `192.168.0.191` | `:8000` (HTTP/WS), `:5001` (TCP Blancas), `:5002` (TCP Negras) | Activo |
| **ESP32-CAM Visión Blancas** | `192.168.0.210` | `:80` → `GET /capture` | Grupo 1 |
| **ESP32-CAM Visión Negras** | `192.168.0.211` | `:80` → `GET /capture` | Grupo 2 |
| **Brazo Blancas (ESP32 WiFi TCP)** | `192.168.0.212` | `:5000` (`PING`, `STATUS`, `ON`, `OFF`, `A a0..a5`) | Conectado |
| **Brazo Negras (`BrazoRobotica` ESP32)** | `192.168.0.213` | `:80` → `ws://192.168.0.213:80/ws` *(Plan B: USB `115200`)* | Grupo 4 |

---

## 2. Instrucciones para los 2 Grupos de Visión (`entrega_v2` en Laptops)

Pueden conectarse al Servidor Central por **cualquiera de estas 3 vías** (todas funcionan en paralelo):

### Vía 1 — TCP directo desde su interfaz `entrega_v2` (SIN programar nada)
En la configuración del brazo dentro de `entrega_v2` (`canal_brazo.py`), elijan **TCP** y modo **`POSICIONES`**:
- **Laptop Visión Blancas:** Host **`192.168.0.191`** · Puerto **`5001`**
- **Laptop Visión Negras:** Host **`192.168.0.191`** · Puerto **`5002`**

Su interfaz envía automáticamente `MODO POSICIONES` → `JUGADA PE2:E4` → `EJECUTAR`, el Servidor Central mueve el brazo físico real correspondiente, lo retira y responde `DONE`.

### Vía 2 — WebSocket bidireccional (recomendado para pausar cámaras al mover brazo)
- **Blancas:** `ws://192.168.0.191:8000/ws/vision/blancas`
- **Negras:** `ws://192.168.0.191:8000/ws/vision/negras`

**Enviar al servidor (JSON):**
```json
{
  "type": "board_observation",
  "side": "blancas",
  "fen": "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1",
  "detected_uci": "e2e4",
  "best_move_uci": "e7e5",
  "eval_cp": 25,
  "confidence": 0.96,
  "camera_ok": true,
  "aruco_ok": true
}
```
Heartbeat cada 10 s: `{"type":"heartbeat","side":"blancas","camera_ok":true,"aruco_ok":true}`

**Recibir del servidor (JSON):**
- `sync_fen`: actualizar tablero local con el FEN oficial.
- `pause_vision` / `resume_vision`: pausar detección mientras cualquier brazo cruza el tablero.
- `trigger_scan`: tomar 1 foto estable tras retirarse el brazo y responder con `board_observation`.
- `ack`: confirmación (`verified`, `verify_mismatch`, `illegal_move`, `heartbeat_ack`).

### Vía 3 — HTTP REST simple (`requests`)
- **Ver estado y FEN oficial:** `GET http://192.168.0.191:8000/api/state`
- **Enviar lectura de cámara:** `POST http://192.168.0.191:8000/api/vision/observation` *(mismo JSON de `board_observation`)*
- **Ordenar jugada UCI directa al brazo del turno:** `POST http://192.168.0.191:8000/api/move/manual`
  ```json
  {"uci": "e2e4", "execute_on_arm": true}
  ```
- **Ejecutar 1 turno automático (Stockfish + brazo):** `POST http://192.168.0.191:8000/api/game/step-engine`
- **Parada de emergencia global:** `POST http://192.168.0.191:8000/api/estop`

---

## 3. Instrucciones para Grupo Brazo Blancas (Ya conectado)
- Firmware WiFi flasheado: `Servidor/brazo_blancas_wifi/brazo_blancas_wifi.ino`
- IP fija: **`192.168.0.212:5000`** (`PCA9685` en `SDA=21, SCL=22`).
- Endpoints de prueba directa de servos en el servidor:
  - `POST /api/arms/blancas/enable` (`ON` a `20 °/s`)
  - `POST /api/arms/blancas/disable` (`OFF`)
  - `POST /api/arms/blancas/joint` → `{"joint": 2, "angle": 110, "speed_dps": 15}`
  - `POST /api/arms/blancas/retract` (pose de reposo)

---

## 4. Instrucciones para Grupo Brazo Negras (`BrazoRobotica`)
- **Opción WiFi (ya configurada en `config.yaml`):** pasar `wifi_manager.cpp` a modo **`WIFI_STA`** en `RoboticaCubiculo_2G` con IP fija **`192.168.0.213`** (puerto `80`, WebSocket `/ws`, sin DNS cautivo) y calibrar `tileSizeMm` en `/chess` al tamaño real del tablero (`30.0 mm`, no `6.0 mm`). En cuanto encienda, el servidor lo detecta automáticamente en ≤3 s.
- **Plan B (USB Serial):** conectar el ESP32 por USB a la PC del servidor y cambiar en `config.yaml` `arms.negras.adapter: "esp32_serial"` + su puerto `COMx`.

---

## 5. Arrancar el Servidor Central (en esta PC)
1. Si van a usar los puertos TCP `5001` y `5002`, ejecutar una vez `abrir_firewall_8000.bat` como **Administrador**.
2. Arrancar con doble clic en `iniciar_servidor.bat` (o `python -m uvicorn main:app --host 0.0.0.0 --port 8000`).
