/*
  Brazo robÃ³tico Blancas â€” ESP32-WROOM-32 + PCA9685 + WiFi TCP (Servidor Central)
  RobÃ³tica Â· UNSAAC 2026-II

  Basado en `brazo_robotico_bt.ino`, reemplazando Bluetooth Classic por WiFi STA
  para conectarse directamente a la red 2.4 GHz del Servidor Central sin celular.

  Conexiones fÃ­sicas (idÃ©nticas a brazo_robotico_bt.ino):
    ESP32 3V3    -> PCA9685 VCC   (lÃ³gica)
    ESP32 GND    -> PCA9685 GND
    ESP32 GPIO21 -> PCA9685 SDA
    ESP32 GPIO22 -> PCA9685 SCL
    Fuente externa regulada -> terminal V+ y GND del PCA9685 (servos)
    GND de la fuente en comÃºn con el GND del ESP32.
    NO unir V+ con 3V3.

  Red WiFi:
    SSID       : RoboticaCubiculo_2G (2.4 GHz)
    IP fija    : 192.168.0.212
    Puerto TCP : 5000

  Protocolo TCP (y USB Serial 115200), una orden por lÃ­nea terminada en \n:
    PING                  responde PONG
    STATUS                responde STATUS enabled=0|1 moving=0|1 vel=N angles=a0,a1,a2,a3,a4,a5
    ON                    habilita los servos y los lleva a HOME
    OFF                   libera los servos (sin torque)
    STOP                  detiene el movimiento en la posiciÃ³n actual
    HOME                  lleva todas las articulaciones a HOME
    S <i> <ang>           mueve la articulaciÃ³n i (0..5) a ang grados
    A a0 a1 a2 a3 a4 a5   mueve las 6 articulaciones a la vez
    V <deg/s>             velocidad de movimiento (1..180 grados/segundo)
    P                     informa el estado detallado y los Ã¡ngulos actuales
    HELP                  lista de comandos
*/

#include <WiFi.h>
#include <Wire.h>
#include <Adafruit_PWMServoDriver.h>

// ---------------- ConfiguraciÃ³n WiFi (2.4 GHz) ----------------
const char* WIFI_SSID = "RoboticaCubiculo_2G";
const char* WIFI_PASS = "CAMBIAR_CLAVE_WIFI";

IPAddress LOCAL_IP(192, 168, 0, 212);
IPAddress GATEWAY(192, 168, 0, 1);
IPAddress SUBNET(255, 255, 255, 0);
const uint16_t TCP_PORT = 5000;

// ---------------- ConfiguraciÃ³n Hardware ----------------
const int SDA_PIN = 21;
const int SCL_PIN = 22;
const uint8_t PCA_ADDR = 0x40;

const float US_MIN = 500.0f;    // 0Â°
const float US_MAX = 2500.0f;   // 180Â°

struct Joint {
  const char* name;
  uint8_t channel;
  float minA, maxA, homeA;
};

const uint8_t NUM_JOINTS = 6;
Joint joints[NUM_JOINTS] = {
  {"base",   0,   0, 180,  90},
  {"hombro", 1,  30, 150,  90},
  {"codo",   2,  30, 150,  90},
  {"muneca", 3,   0, 180,  90},
  {"giro",   4,   0, 180,  90},
  {"pinza",  5,  40, 140,  90}
};

// ---------------- Estado ----------------
Adafruit_PWMServoDriver pca(PCA_ADDR);
WiFiServer tcpServer(TCP_PORT);
WiFiClient tcpClient;

float curAngle[NUM_JOINTS];
float tgtAngle[NUM_JOINTS];
float speedDegS = 30.0f;
bool  enabled   = false;
bool  pcaOnline = false;
unsigned long lastUpdate = 0;
unsigned long lastWifiCheck = 0;
const unsigned long UPDATE_MS = 20;

String tcpBuf, usbBuf;

// ---------------- Funciones de servo ----------------
void writeAngle(uint8_t i, float angle) {
  if (!pcaOnline) return;
  float us = US_MIN + (angle / 180.0f) * (US_MAX - US_MIN);
  pca.writeMicroseconds(joints[i].channel, (uint16_t)us);
}

float clampAngle(uint8_t i, float a) {
  if (a < joints[i].minA) a = joints[i].minA;
  if (a > joints[i].maxA) a = joints[i].maxA;
  return a;
}

bool isArmMoving() {
  if (!enabled) return false;
  for (uint8_t i = 0; i < NUM_JOINTS; i++) {
    if (fabs(tgtAngle[i] - curAngle[i]) >= 0.05f) return true;
  }
  return false;
}

void releaseAll() {
  if (pcaOnline) {
    for (uint8_t i = 0; i < NUM_JOINTS; i++) {
      pca.setPWM(joints[i].channel, 0, 4096);
    }
  }
  enabled = false;
}

void enableAtHome() {
  for (uint8_t i = 0; i < NUM_JOINTS; i++) {
    curAngle[i] = tgtAngle[i] = joints[i].homeA;
    writeAngle(i, curAngle[i]);
  }
  enabled = true;
}

void updateMotion() {
  unsigned long now = millis();
  if (now - lastUpdate < UPDATE_MS) return;
  float dt = (now - lastUpdate) / 1000.0f;
  lastUpdate = now;
  if (!enabled) return;

  float step = speedDegS * dt;
  for (uint8_t i = 0; i < NUM_JOINTS; i++) {
    float diff = tgtAngle[i] - curAngle[i];
    if (fabs(diff) < 0.01f) continue;
    if (fabs(diff) <= step) curAngle[i] = tgtAngle[i];
    else curAngle[i] += (diff > 0 ? step : -step);
    writeAngle(i, curAngle[i]);
  }
}

// ---------------- Comandos ----------------
void printCompactStatus(Stream &out) {
  out.printf("STATUS enabled=%d moving=%d pca=%d vel=%.0f angles=%.1f,%.1f,%.1f,%.1f,%.1f,%.1f\n",
             enabled ? 1 : 0,
             isArmMoving() ? 1 : 0,
             pcaOnline ? 1 : 0,
             speedDegS,
             curAngle[0], curAngle[1], curAngle[2],
             curAngle[3], curAngle[4], curAngle[5]);
}

void printStatus(Stream &out) {
  out.printf("ESTADO enabled=%d moving=%d pca=%d vel=%.0f ip=%s\n",
             enabled ? 1 : 0, isArmMoving() ? 1 : 0, pcaOnline ? 1 : 0,
             speedDegS, WiFi.localIP().toString().c_str());
  for (uint8_t i = 0; i < NUM_JOINTS; i++) {
    out.printf("  %u %-7s ch=%u actual=%.1f destino=%.1f [%.0f..%.0f]\n",
               i, joints[i].name, joints[i].channel, curAngle[i], tgtAngle[i],
               joints[i].minA, joints[i].maxA);
  }
}

void printHelp(Stream &out) {
  out.println("Comandos: PING | STATUS | ON | OFF | STOP | HOME | S <i> <ang> | A a0..a5 | V <deg/s> | P | HELP");
}

void handleLine(String line, Stream &out) {
  line.trim();
  if (line.length() == 0) return;
  line.toUpperCase();
  const char* s = line.c_str();

  if (line == "PING") {
    out.println("PONG");
  } else if (line == "STATUS") {
    printCompactStatus(out);
  } else if (line == "ON") {
    enableAtHome();
    out.println("OK ON (servos en HOME)");
  } else if (line == "OFF") {
    releaseAll();
    out.println("OK OFF (servos liberados)");
  } else if (line == "STOP") {
    for (uint8_t i = 0; i < NUM_JOINTS; i++) tgtAngle[i] = curAngle[i];
    out.println("OK STOP");
  } else if (line == "HOME") {
    if (!enabled) { out.println("ERR enviar ON primero"); return; }
    for (uint8_t i = 0; i < NUM_JOINTS; i++) tgtAngle[i] = joints[i].homeA;
    out.println("OK HOME");
  } else if (line == "P") {
    printStatus(out);
  } else if (line == "HELP") {
    printHelp(out);
  } else if (line[0] == 'V') {
    float v;
    if (sscanf(s, "V %f", &v) == 1 && v >= 1 && v <= 180) {
      speedDegS = v;
      out.printf("OK V %.0f\n", v);
    } else {
      out.println("ERR uso: V <1..180>");
    }
  } else if (line[0] == 'S') {
    int i;
    float a;
    if (sscanf(s, "S %d %f", &i, &a) == 2 && i >= 0 && i < NUM_JOINTS) {
      if (!enabled) { out.println("ERR enviar ON primero"); return; }
      tgtAngle[i] = clampAngle(i, a);
      out.printf("OK S %d %.1f\n", i, tgtAngle[i]);
    } else {
      out.println("ERR uso: S <0..5> <angulo>");
    }
  } else if (line[0] == 'A') {
    float a[NUM_JOINTS];
    int n = sscanf(s, "A %f %f %f %f %f %f", &a[0], &a[1], &a[2], &a[3], &a[4], &a[5]);
    if (n == NUM_JOINTS) {
      if (!enabled) { out.println("ERR enviar ON primero"); return; }
      for (uint8_t i = 0; i < NUM_JOINTS; i++) tgtAngle[i] = clampAngle(i, a[i]);
      out.println("OK A");
    } else {
      out.println("ERR uso: A a0 a1 a2 a3 a4 a5");
    }
  } else {
    out.println("ERR comando desconocido (HELP)");
  }
}

void pollStream(Stream &in, String &buf) {
  while (in.available()) {
    char c = (char)in.read();
    if (c == '\r') continue;
    if (c == '\n') {
      handleLine(buf, in);
      buf = "";
    } else if (buf.length() < 96) {
      buf += c;
    }
  }
}

// ---------------- WiFi ----------------
void connectWiFi() {
  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  if (!WiFi.config(LOCAL_IP, GATEWAY, SUBNET)) {
    Serial.println("[WIFI] Advertencia: fallo WiFi.config IP fija");
  }
  Serial.printf("[WIFI] Conectando a '%s' (IP fija %s)...\n",
                WIFI_SSID, LOCAL_IP.toString().c_str());
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  unsigned long t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < 15000) {
    delay(250);
    Serial.print(".");
  }
  Serial.println();

  if (WiFi.status() == WL_CONNECTED) {
    WiFi.setSleep(false);
    Serial.printf("[WIFI] CONECTADO! IP=%s RSSI=%d dBm | TCP puerto %u\n",
                  WiFi.localIP().toString().c_str(), WiFi.RSSI(), TCP_PORT);
  } else {
    Serial.println("[WIFI] No se pudo conectar en 15s (reintentara automaticamente).");
  }
}

void maintainWiFi() {
  unsigned long now = millis();
  if (now - lastWifiCheck < 5000) return;
  lastWifiCheck = now;
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("[WIFI] Conexion perdida, reintentando...");
    WiFi.reconnect();
  }
}

void pollTcpServer() {
  if (tcpServer.hasClient()) {
    WiFiClient incoming = tcpServer.accept();
    if (tcpClient && tcpClient.connected()) {
      tcpClient.stop();
    }
    tcpClient = incoming;
    tcpClient.setNoDelay(true);
    tcpBuf = "";
    Serial.printf("[TCP] Cliente conectado desde %s\n", tcpClient.remoteIP().toString().c_str());
  }
  if (tcpClient && tcpClient.connected()) {
    pollStream(tcpClient, tcpBuf);
  }
}

// ---------------- Arduino ----------------
void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println();
  Serial.println("==========================================");
  Serial.println("  Brazo Blancas ESP32 - WiFi TCP :5000");
  Serial.println("==========================================");

  Wire.begin(SDA_PIN, SCL_PIN);
  Wire.beginTransmission(PCA_ADDR);
  if (Wire.endTransmission() == 0) {
    pcaOnline = true;
    Serial.println("[I2C] PCA9685 DETECTADO en 0x40");
    pca.begin();
    pca.setOscillatorFrequency(27000000);
    pca.setPWMFreq(50);
    delay(10);
  } else {
    pcaOnline = false;
    Serial.println("[I2C] PCA9685 NO RESPONDE (revisar SDA=21/SCL=22/VCC/GND)");
  }

  for (uint8_t i = 0; i < NUM_JOINTS; i++) {
    curAngle[i] = tgtAngle[i] = joints[i].homeA;
  }
  releaseAll(); // Arranca sin energizar servos por seguridad

  connectWiFi();
  tcpServer.begin();
  tcpServer.setNoDelay(true);
  Serial.printf("[TCP] Servidor listo en %s:%u\n", WiFi.localIP().toString().c_str(), TCP_PORT);
  printHelp(Serial);
  lastUpdate = millis();
}

void loop() {
  maintainWiFi();
  pollTcpServer();
  pollStream(Serial, usbBuf);
  updateMotion();
}

