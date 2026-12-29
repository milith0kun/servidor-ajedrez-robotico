# Guía de Conexión para los 4 Grupos (Red WiFi del Servidor Central)

> **RED ACTIVA VERIFICADA (2.4 GHz — Lista para ESP32 y ESP32-CAM)**
> - **SSID:** `RoboticaCubiculo_2G` (2.4 GHz, Canal 5)
> - **IP del Servidor Central (esta PC):** **`192.168.0.191`** · **Puerto:** **`8000`**
> - **Gateway:** **`192.168.0.1`** · **Máscara:** **`255.255.255.0`**
> - **Dashboard Web:** `http://192.168.0.191:8000`

---

## 1. Tabla Maestra de IPs y Puertos

| Grupo / Dispositivo | Hardware | IP Fija (Router `192.168.0.x`) | IP Fija (Hotspot PC) | Puerto / Endpoint | Protocolo |
|---|---|---|---|---|---|
| **Servidor Central (Esta PC)** | PC Windows (FastAPI) | **`192.168.0.191`** | **`192.168.137.1`** | **`:8000`** (`/` Dashboard, `/ws/vision/{color}`) | HTTP + WebSocket |
| **Grupo 1 — Visión Blancas** | ESP32-CAM #1 (cámara cenital) | **`192.168.0.210`** | `192.168.137.210` | **`:80`** → `GET /capture` | HTTP JPEG |
| **Grupo 1 — PC Visión Blancas** | PC `entrega_v2` | DHCP (ej. `.11`) | DHCP | Conecta a `ws://<IP_SERVIDOR>:8000/ws/vision/blancas` | WebSocket cliente |
| **Grupo 2 — Visión Negras** | ESP32-CAM #2 (cámara cenital) | **`192.168.0.211`** | `192.168.137.211` | **`:80`** → `GET /capture` | HTTP JPEG |
| **Grupo 2 — PC Visión Negras** | PC `entrega_v2` | DHCP (ej. `.12`) | DHCP | Conecta a `ws://<IP_SERVIDOR>:8000/ws/vision/negras` | WebSocket cliente |
| **Grupo 3 — Brazo Blancas (App)** | Celular Flutter → BT → ESP32 #3 | DHCP o fija `.212` | DHCP | **`:8080`** (`POST /jugada`, `GET /estado`) | HTTP/JSON + `Bearer` |
| **Grupo 3 — Brazo Blancas (Directo WiFi opc.)** | ESP32-WROOM #3 (sin celular) | **`192.168.0.212`** | `192.168.137.212` | **`:5000`** (`A a0..a5`, `ON`, `STOP`, `HOME`) | TCP texto plano |
| **Grupo 4 — Brazo Negras** | ESP32 (`BrazoRobotica` + PCA9685) | **`192.168.0.213`** | `192.168.137.213` | **`:80`** → `ws://192.168.0.213:80/ws` *(Plan B: USB 115200)* | WebSocket JSON |
| **PC Espectadora (Opcional)** | PC `entrega_v2` / Navegador | DHCP | DHCP | **UDP `:45454`** o navegador `http://<IP_SERVIDOR>:8000` | UDP JSON / Web |

---

## 2. Qué tiene que modificar CADA GRUPO

### A. Grupos 1 y 2 — Visión (`entrega_v2` + sus 2 ESP32-CAM)

#### Paso 1: Cambiar el ESP32-CAM de modo AP (`192.168.4.1`) a modo STA (cliente WiFi)
En el sketch de Arduino del ESP32-CAM (`CameraWebServer.ino` o similar), reemplazar el bloque `WiFi.softAP(...)` por:

```cpp
#include <WiFi.h>

const char* WIFI_SSID = "RoboticaCubiculo_2G";  // Red 2.4 GHz verificada
const char* WIFI_PASS = "CLAVE_WIFI";

// Grupo 1 (Blancas) usa 210 | Grupo 2 (Negras) usa 211
IPAddress local_IP(192, 168, 0, 210);           // Hotspot Windows: (192, 168, 137, 210)
IPAddress gateway(192, 168, 0, 1);              // Hotspot Windows: (192, 168, 137, 1)
IPAddress subnet(255, 255, 255, 0);

void setupWifiCam() {
  WiFi.mode(WIFI_STA);
  WiFi.config(local_IP, gateway, subnet);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  while (WiFi.status() != WL_CONNECTED) {
    delay(300);
    Serial.print(".");
  }
  WiFi.setSleep(false);
  Serial.print("\nESP32-CAM lista en: http://");
  Serial.println(WiFi.localIP());
}
```

- **Puerto que expone la ESP32-CAM:** **`80`** (`http://192.168.0.210/capture` para Blancas, `http://192.168.0.211/capture` para Negras).
- **Regla importante:** Usar solo `/capture` (fotos individuales) y **no dejar abierto `/stream`** en el navegador durante la partida para no saturar el canal 2.4 GHz.

#### Paso 2: En la PC de cada grupo de visión (`entrega_v2`)
1. Conectar la PC a la misma red WiFi.
2. En la configuración de `entrega_v2`, cambiar la IP de la cámara de `192.168.4.1` a **`192.168.0.210`** (Blancas) o **`192.168.0.211`** (Negras).
3. Conectar al Servidor Central por WebSocket:
   - Blancas → `ws://192.168.0.191:8000/ws/vision/blancas`
   - Negras → `ws://192.168.0.191:8000/ws/vision/negras`
   - **Mensajes que envía Visión → Servidor (JSON):**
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
   - **Mensajes que recibe Visión ← Servidor (JSON):**
     - `{"type": "pause_vision", "reason": "arm_moving"}` → pausar lecturas mientras un brazo se mueve.
     - `{"type": "resume_vision"}` → reanudar lecturas.
     - `{"type": "trigger_scan", "expected_fen": "..."}` → capturar 1 foto y enviar `board_observation`.
     - `{"type": "sync_fen", "fen": "..."}` → sincronizar tablero local.

---

### B. Grupo 3 — Brazo Blancas (Tu grupo: App Flutter + `brazo_robotico_bt.ino`)

#### Opción A (Más rápida — Cero cambios en el ESP32)
1. Mantener `brazo_robotico_bt.ino` tal cual (Bluetooth Classic SPP hacia el celular).
2. Conectar el celular Android a la misma red WiFi.
3. En la App Flutter → **Cinemática → Medidas del brazo → Juego de ajedrez**:
   - Calibrar esquinas `a1`, `h1`, `a8`, zona de `Descarte` y activar **Retirar tras jugada**.
   - Encender **Control remoto** (escucha en el **puerto `8080`**).
   - Mantener pantalla encendida y motores en `ON`.
4. Pasarle al Servidor Central (en `central_server/config.yaml`):
   - `adapter: "flutter_http"`
   - `base_url: "http://<IP_DEL_CELULAR>:8080"`
   - `token: "<CLAVE_MOSTRADA_EN_LA_APP>"`

#### Opción B (Si desean conectar el ESP32 directo por WiFi sin celular)
En `brazo_robotico_bt.ino`, reemplazar `BluetoothSerial` por `WiFiServer(5000)` en modo `WIFI_STA` con IP fija **`192.168.0.212`**, reutilizando exactamente la misma función `handleLine(buf, client)` (comandos `ON`, `STOP`, `HOME`, `A a0..a5`, `V vel`). En el servidor central se configura `adapter: "esp32_tcp"`, `tcp_host: "192.168.0.212"`, `tcp_port: 5000`.

---

### C. Grupo 4 — Brazo Negras (`BrazoRobotica` — ESP32 + PCA9685)

#### Opción A (WiFi STA — Recomendada)
Modificar `arduino/BrazoRobotica/wifi_manager.cpp` en `wifiBegin()` para que intente conectarse primero en modo `WIFI_STA` con IP fija **`192.168.0.213`** y solo levante el SoftAP si falla tras 10 segundos:

```cpp
// En config.h agregar:
#define STA_SSID       "RoboticaCubiculo_2G"  // Red 2.4 GHz verificada
#define STA_PASSWORD   "CLAVE_WIFI"
#define STA_USE_STATIC_IP 1

// En wifi_manager.cpp -> wifiBegin():
WiFi.persistent(false);
WiFi.disconnect(true);
delay(50);
WiFi.mode(WIFI_STA);

#if STA_USE_STATIC_IP
IPAddress local_IP(192, 168, 0, 213);         // Hotspot Windows: (192, 168, 137, 213)
IPAddress gateway(192, 168, 0, 1);            // Hotspot Windows: (192, 168, 137, 1)
IPAddress subnet(255, 255, 255, 0);
WiFi.config(local_IP, gateway, subnet);
#endif

WiFi.begin(STA_SSID, STA_PASSWORD);
unsigned long t0 = millis();
while (WiFi.status() != WL_CONNECTED && millis() - t0 < 10000) {
  delay(250);
}

if (WiFi.status() == WL_CONNECTED) {
  WiFi.setSleep(false);
  // IMPORTANTE: en modo STA NO iniciar s_dns.start(53, "*", ip)
  if (MDNS.begin(mdnsLabel().c_str())) MDNS.addService("http", "tcp", HTTP_PORT);
  setupRoutes();
  s_server.begin();
  Serial.printf("[WIFI] STA conectado! ws://%s/ws\n", WiFi.localIP().toString().c_str());
  return true;
}
// Si no conectó en 10s, continuar con el SoftAP actual (fallback de seguridad)
```

- **Puerto que expone Brazo 2:** **`80`** (`ws://192.168.0.213:80/ws`).
- **Calibración obligatoria en su Web UI (`/chess`):** cambiar `tileSizeMm` de `6.0` mm al tamaño real del tablero (ej. **`30.0` mm**), ajustar `originX/Y/Z` (`a1`) y `captureZone`.
- **Nota de ancho de banda:** si este brazo usa ESP32-CAM pero las cámaras de visión son las otras 2 ESP32-CAM, dejar `ENABLE_CAMERA 0` o no abrir `:81/stream`.

#### Opción B (Plan B sin tocar el firmware de Brazo 2)
Conectar el ESP32 de Brazo 2 por **cable USB** a la PC del Servidor Central y poner en `config.yaml`:
- `adapter: "esp32_serial"`
- `serial_port: "COMx"` (115200 baud)

---

## 3. Paso único en la PC del Servidor Central (Firewall Windows)

Ejecutar **una sola vez** en PowerShell (como Administrador) para permitir que los 4 grupos entren al puerto **`8000`**:

```powershell
New-NetFirewallRule -DisplayName "Servidor Ajedrez Robotico 8000" -Direction Inbound -Protocol TCP -LocalPort 8000 -Action Allow
```
