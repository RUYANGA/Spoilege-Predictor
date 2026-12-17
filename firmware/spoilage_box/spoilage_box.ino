/*
  Fresh Produce Spoilage Predictor - Group 5
  ESP32 DOIT DevKit V1 firmware (posts to the Django server)

  Reads DHT22, MQ-135, load cell + HX711, MC-38 door sensor.
  Every minute: averages, converts to units, classifies, sends one JSON
  record to the server over WiFi (buffers records if WiFi is down).

  Libraries (Arduino IDE > Tools > Manage Libraries):
    - "DHT sensor library" by Adafruit (+ "Adafruit Unified Sensor")
    - "HX711" by Bogdan Necula
    - "ArduinoJson" by Benoit Blanchon (v7)

  Board: Tools > Board > ESP32 Arduino > "DOIT ESP32 DEVKIT V1"
         (install "esp32" by Espressif in Tools > Board > Boards Manager first)

  Serial commands (115200 baud, Serial Monitor, line ending "Newline"):
    t  = tare (empty tray on the load cell)
    c  = calibrate with a known 500 g weight on the tray
    n  = new batch: saves current weight as W0 and current gas resistance as R0
    s  = status: WiFi, server, calibration and buffered records
*/

#include <WiFi.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include <DHT.h>
#include "HX711.h"

// ---------- EDIT THESE ----------
const char* WIFI_SSID     = "YOUR_WIFI_NAME";      // 2.4 GHz network (the ESP32 can't join 5 GHz)
const char* WIFI_PASSWORD = "YOUR_WIFI_PASSWORD";
// Laptop IP on the SAME WiFi + the port the server runs on (PORT=8080 ./scripts/run.sh).
// Find the IP with `hostname -I` (Linux) or `ipconfig` (Windows). Never use 127.0.0.1 here.
const char* SERVER_URL    = "http://172.31.92.181:8080/api/readings/";
const char* API_KEY       = "group5-esp32-key";   // must match DEVICE_API_KEY in src/config/settings.py
const char* DEVICE_ID     = "box-01";
const char* BATCH_ID      = "B";                  // same code as the batch on the Batches page
const char* PRODUCE       = "tomato";             // tomato, banana, avocado, mango, cabbage or other
// --------------------------------

// ---------- PINS ----------
#define PIN_DHT      4    // DHT22 data
#define PIN_MQ135    34   // MQ-135 AO through divider (ADC1 pin, works with WiFi)
#define PIN_HX_DT    16   // HX711 DT
#define PIN_HX_SCK   17   // HX711 SCK
#define PIN_DOOR     27   // MC-38 (other wire to GND)
#define PIN_BUZZER   25
#define PIN_LED_OK   32   // green LED
#define PIN_LED_ALERT 33  // red LED

// ---------- CONSTANTS FROM THE SLIDES ----------
const float DIVIDER_RATIO = 1.5;    // MQ-135 5 V -> 3.3 V divider
const float RL_KOHM       = 10.0;   // MQ-135 load resistor
const float CAL_WEIGHT_G  = 500.0;  // known calibration weight

DHT dht(PIN_DHT, DHT22);
HX711 scale;
Preferences prefs;

float scaleFactor = 152.0;  // updated by 'c' command, saved in flash
float R0_kohm     = 35.0;   // updated by 'n' command
float W0_g        = 0;      // updated by 'n' command

// ---------- accumulators for one-minute averages ----------
float sumT = 0, sumH = 0, sumRs = 0, sumW = 0;
int   nT = 0, nRs = 0, nW = 0;

// ---------- door (interrupt) ----------
volatile bool doorChanged = false;
int  openingsThisMinute = 0;
bool lidOpen = false;
unsigned long lidOpenedAt = 0, openSecondsThisMinute = 0;
int  openingsLastHour[60] = {0};  // ring buffer, one slot per minute
int  hourSlot = 0;

// ---------- offline buffer ----------
const int BUF_SIZE = 120;           // 2 hours of records
String buffer[BUF_SIZE];
int bufHead = 0, bufCount = 0;

unsigned long lastDht = 0, lastGas = 0, lastWeight = 0, lastMinute = 0;

void IRAM_ATTR onDoor() { doorChanged = true; }

// ---------------- helpers ----------------
float readRs_kohm() {
  long sum = 0;
  for (int i = 0; i < 10; i++) { sum += analogRead(PIN_MQ135); delay(2); }
  float adc = sum / 10.0;
  float v = adc / 4095.0 * 3.3 * DIVIDER_RATIO;   // V = ADC / 4095 x 3.3 x 1.5
  if (v < 0.01) v = 0.01;
  return RL_KOHM * (5.0 - v) / v;                  // Rs = RL x (5 - V) / V
}

const char* classTemp(float t)  { return t < 15 ? "Cool" : (t <= 25 ? "Room" : "Warm"); }
const char* classHum(float h)   { return h < 60 ? "Dry"  : (h <= 85 ? "Normal" : "Humid"); }
const char* classGas(float g)   { return g < 1.3 ? "Fresh" : (g <= 2.0 ? "Ripening" : "Spoiling"); }
const char* classLoss(float l)  { return l < 2 ? "Low" : (l <= 5 ? "Medium" : "High"); }

void connectWiFi() {
  if (WiFi.status() == WL_CONNECTED) return;
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < 8000) delay(250);
  Serial.println(WiFi.status() == WL_CONNECTED ? "WiFi connected: " + WiFi.localIP().toString()
                                               : "WiFi not available, buffering");
}

int lastHttpCode = 0;

bool postJson(const String& body) {
  if (WiFi.status() != WL_CONNECTED) return false;
  HTTPClient http;
  http.setTimeout(5000);
  http.begin(SERVER_URL);
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-API-KEY", API_KEY);
  int code = http.POST(body);
  lastHttpCode = code;
  if (code == 200 || code == 201) {
    Serial.printf("Sent to server (%d)\n", code);
  } else if (code == 401) {
    Serial.println("Server refused the record (401): API_KEY does not match DEVICE_API_KEY.");
  } else if (code == 400) {
    Serial.println("Server rejected the record (400): " + http.getString());
  } else if (code < 0) {
    Serial.printf("Cannot reach the server (%s). Check SERVER_URL, that the server is running "
                  "with 0.0.0.0, and that the laptop firewall allows the port.\n",
                  http.errorToString(code).c_str());
  } else {
    Serial.printf("Server answered %d\n", code);
  }
  http.end();
  return code == 200 || code == 201;
}

void bufferPush(const String& s) {
  buffer[(bufHead + bufCount) % BUF_SIZE] = s;
  if (bufCount < BUF_SIZE) bufCount++; else bufHead = (bufHead + 1) % BUF_SIZE; // drop oldest
}

void flushBuffer() {
  while (bufCount > 0 && postJson(buffer[bufHead])) {
    bufHead = (bufHead + 1) % BUF_SIZE;
    bufCount--;
  }
}

void beep(int ms) { digitalWrite(PIN_BUZZER, HIGH); delay(ms); digitalWrite(PIN_BUZZER, LOW); }

void handleSerial() {
  if (!Serial.available()) return;
  char c = Serial.read();
  if (c == 't') {
    scale.tare(20);
    Serial.println("Tared (empty tray).");
  } else if (c == 'c') {
    long raw = scale.get_value(20);           // raw - tare
    scaleFactor = raw / CAL_WEIGHT_G;         // scale = (raw - tare) / 500 g
    scale.set_scale(scaleFactor);
    prefs.putFloat("scale", scaleFactor);
    Serial.printf("Scale factor = %.2f\n", scaleFactor);
  } else if (c == 'n') {
    W0_g = scale.get_units(20);
    R0_kohm = readRs_kohm();
    prefs.putFloat("W0", W0_g);
    prefs.putFloat("R0", R0_kohm);
    Serial.printf("New batch: W0 = %.1f g, R0 = %.1f kOhm\n", W0_g, R0_kohm);
  } else if (c == 's') {
    Serial.printf("WiFi: %s %s\n", WiFi.status() == WL_CONNECTED ? "connected" : "NOT connected",
                  WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString().c_str() : "");
    Serial.printf("Server: %s (last answer %d)\n", SERVER_URL, lastHttpCode);
    Serial.printf("Batch %s (%s), W0 = %.1f g, R0 = %.1f kOhm, scale = %.2f\n",
                  BATCH_ID, PRODUCE, W0_g, R0_kohm, scaleFactor);
    Serial.printf("Weight now: %.1f g, buffered records: %d\n", scale.get_units(5), bufCount);
  }
}

// ---------------- setup ----------------
void setup() {
  Serial.begin(115200);
  pinMode(PIN_DOOR, INPUT_PULLUP);           // closed = 0, open = 1
  pinMode(PIN_BUZZER, OUTPUT);
  pinMode(PIN_LED_OK, OUTPUT);
  pinMode(PIN_LED_ALERT, OUTPUT);
  analogReadResolution(12);                  // 0..4095
  analogSetPinAttenuation(PIN_MQ135, ADC_11db); // full 0..3.3 V range

  dht.begin();
  scale.begin(PIN_HX_DT, PIN_HX_SCK);

  prefs.begin("spoilage", false);
  scaleFactor = prefs.getFloat("scale", scaleFactor);
  R0_kohm     = prefs.getFloat("R0", R0_kohm);
  W0_g        = prefs.getFloat("W0", 0);
  scale.set_scale(scaleFactor);
  scale.tare(20);   // start with the EMPTY tray, then put the produce on

  lidOpen = digitalRead(PIN_DOOR) == HIGH;
  attachInterrupt(digitalPinToInterrupt(PIN_DOOR), onDoor, CHANGE);

  connectWiFi();
  configTime(2 * 3600, 0, "pool.ntp.org");   // Kigali time (UTC+2) for timestamps
  Serial.printf("Device %s, batch %s (%s) -> %s\n", DEVICE_ID, BATCH_ID, PRODUCE, SERVER_URL);
  Serial.println("Ready. Commands: t = tare, c = calibrate (500 g), n = new batch, s = status");
}

// ---------------- loop ----------------
void loop() {
  unsigned long now = millis();
  handleSerial();

  // Door: count 0 -> 1 -> 0 as one opening, measure open time
  if (doorChanged) {
    doorChanged = false;
    delay(30);                                   // debounce
    bool open = digitalRead(PIN_DOOR) == HIGH;
    if (open && !lidOpen) { lidOpen = true; lidOpenedAt = now; }
    else if (!open && lidOpen) {
      lidOpen = false;
      openingsThisMinute++;
      openSecondsThisMinute += (now - lidOpenedAt) / 1000;
    }
  }

  // DHT22 every 2 s
  if (now - lastDht >= 2000) {
    lastDht = now;
    float t = dht.readTemperature(), h = dht.readHumidity();
    if (!isnan(t) && !isnan(h)) { sumT += t; sumH += h; nT++; }   // checksum failures return NaN
  }
  // MQ-135 every 1 s
  if (now - lastGas >= 1000) { lastGas = now; sumRs += readRs_kohm(); nRs++; }
  // Load cell every 1 s (HX711 averages internally)
  if (now - lastWeight >= 1000 && scale.is_ready()) { lastWeight = now; sumW += scale.get_units(5); nW++; }

  // ---------- every minute ----------
  if (now - lastMinute >= 60000) {
    lastMinute = now;
    if (nT == 0 || nRs == 0 || nW == 0) { Serial.println("Missing sensor data this minute"); return; }

    float T  = sumT / nT, H = sumH / nT;
    float Rs = sumRs / nRs;
    float W  = sumW / nW;
    sumT = sumH = sumRs = sumW = 0; nT = nRs = nW = 0;

    float gasIndex = R0_kohm / Rs;                               // fresh box = 1.0
    float lossPct  = W0_g > 0 ? (W0_g - W) / W0_g * 100.0 : 0;   // weight lost since storage

    // openings in the last hour
    openingsLastHour[hourSlot] = openingsThisMinute;
    hourSlot = (hourSlot + 1) % 60;
    int openingsHour = 0;
    for (int i = 0; i < 60; i++) openingsHour += openingsLastHour[i];
    bool leftOpen = lidOpen && (now - lidOpenedAt > 5UL * 60 * 1000);
    const char* doorClass = leftOpen ? "Left open" : (openingsHour > 5 ? "Opened often" : "Closed");

    // ---------- local alerts ----------
    bool alert = leftOpen || gasIndex > 2.0;
    digitalWrite(PIN_LED_ALERT, alert);
    digitalWrite(PIN_LED_OK, !alert);
    if (alert) beep(200);

    // ---------- build JSON record ----------
    JsonDocument doc;
    doc["device_id"]      = DEVICE_ID;
    doc["batch_id"]       = BATCH_ID;
    doc["produce"]        = PRODUCE;
    doc["temp_c"]         = round(T * 10) / 10.0;
    doc["humidity"]       = round(H * 10) / 10.0;
    doc["gas_index"]      = round(gasIndex * 100) / 100.0;
    doc["weight_g"]       = round(W);
    doc["weight_loss_pct"]= round(lossPct * 10) / 10.0;
    doc["openings"]       = openingsThisMinute;
    doc["open_seconds"]   = openSecondsThisMinute;
    doc["temp_class"]     = classTemp(T);
    doc["hum_class"]      = classHum(H);
    doc["gas_class"]      = classGas(gasIndex);
    doc["loss_class"]     = classLoss(lossPct);
    doc["door_class"]     = doorClass;
    time_t ts = time(nullptr);
    if (ts > 1700000000) doc["ts"] = (long)ts; // real time, so buffered records keep their minute
    String body; serializeJson(doc, body);
    Serial.println(body);

    openingsThisMinute = 0; openSecondsThisMinute = 0;

    connectWiFi();
    flushBuffer();                            // send older records first
    if (bufCount > 0 || !postJson(body)) bufferPush(body);
  }
}
