/*
  Fresh Produce Spoilage Predictor - Group 5
  CONSOLE VERSION: shows everything in the Serial Monitor. No LCD.
  No WiFi: the laptop reads the records over USB (python manage.py read_serial).

  Board: "WEMOS D1 R32"
  Parts: DHT22, HX711 + 5 kg load cell, MQ-135, MC-38 reed switch, active buzzer
  Fixed wiring (see the "Spoilage box wiring" guide):
    MQ-135 AO -> IO34 (VCC on 3.3V, never 5V)   MC-38 -> IO23 (D11) and GND (no power wire)
    Buzzer +  -> IO25 (D3), buzzer - -> GND      DHT22 (IO26), HX711 (DT IO17, SCK IO27): found automatically
  Libraries: "DHT sensor library" (Adafruit), "HX711 Arduino Library" (Bogdan Necula)

  MQ-135: no resistors are used, so its VCC must be on 3.3V, NEVER 5V.

  Serial Monitor at 115200. Send one letter:
    t = tare (empty tray)       c = calibrate (500 g on the tray)
    n = new batch (produce on the tray)      p = find the sensor pins again
    b = buzzer test (3 beeps)
    l = lid test: for 20 s, show every free pin that is connected to GND

  Output
    Every 5 s : a readable block for people (Temperature, Humidity, Weight, Gas, ...).
    Every 1 s : one JSON frame for the database (and at once when the lid opens or closes).
                Every sensor channel has a unique id "<DEVICE_ID>/<channel>" and sends its RAW
                value; the board's calibration constants travel with it so the server applies
                the same formulas:
      {"device_id":"box-01","seq":12,"uptime_s":24,
       "sensors":{"box-01/dht22-t":245,"box-01/dht22-h":705,"box-01/mq135":560.4,
                  "box-01/hx711":85620,"box-01/mc38":0},
       "cal":{"tare":1406,"scale":167.2,"r0":61.8,"w0":1508},"openings":0,"open_s":0}
*/
#include <Preferences.h>
#include <DHT.h>
#include <HX711.h>

// ---------- identity and data rate ----------
const char* DEVICE_ID = "box-01";                  // unique per box; prefixes every sensor id
const unsigned long FRAME_MS = 1000;               // one record every second (the DHT22 itself
                                                   // updates every 2 s, so it repeats once)

// ---------- MC-38 lid switch (4th sensor) and buzzer ----------
// The switch goes between IO23 and GND, the buzzer between IO25 (+) and GND (-).
// Neither pin is in the pin search below, so the search never disturbs them.
// Set HAS_DOOR to false only if the switch is not fitted (an empty IO23 reads "open").
const bool HAS_DOOR = true;
const int PIN_DOOR = 23;
const int PIN_BUZZER = 25;                         // buzzer + on IO25, - on GND
// Active buzzer (beeps by itself on 3.3 V, the usual kit part): false.
// Passive buzzer (only clicks when given 3.3 V): true, so the board plays a 2.7 kHz tone.
const bool BUZZER_PASSIVE = false;

const int PIN_GAS = 34;
int pinDht = 26, pinDt = 17, pinSck = 27;          // real wiring, used if the search finds nothing
const int SEARCH[] = {26, 17, 16, 27, 14, 4, 13, 19, 18};   // never IO23 (lid) or IO25 (buzzer)
const int SEARCH_N = 9;

const float GAS_VCC = 3.3;                         // MQ-135 supply voltage
const float RL = 10.0;                             // kOhm, slide 8 (cancels out in the index)
const float CAL_WEIGHT = 500.0;                    // grams

DHT* dht = nullptr;
HX711 scaleChip;
Preferences store;

float tareRaw = 0, scaleF = 0, r0 = 0, w0 = 0;     // saved, so a restart does not lose them
float temp = NAN, hum = NAN, rawW = NAN, gasV = NAN, gasAdc = NAN, rs = NAN;
unsigned long dhtAt = 0, rawAt = 0;

// lid
bool doorOpen = false;
unsigned long doorOpenedAt = 0, doorCheckAt = 0;
int openingsSinceFrame = 0;
unsigned long frameSeq = 0;
bool frameNow = false;                             // lid changed: send a frame at once

// ---------- Values ----------
float grams()    { return (scaleF != 0 && !isnan(rawW)) ? (rawW - tareRaw) / scaleF : NAN; }
float gasIndex() { return (r0 > 0 && !isnan(rs)) ? r0 / rs : NAN; }
float lossPct()  { return w0 > 0 ? (w0 - grams()) / w0 * 100 : NAN; }

const char* classT(float t) { return isnan(t) ? "?" : t < 15 ? "Cool" : t <= 25 ? "Room" : "Warm"; }
const char* classH(float h) { return isnan(h) ? "?" : h < 60 ? "Dry" : h <= 85 ? "Normal" : "Humid"; }
const char* classG(float g) { return isnan(g) ? "?" : g < 1.3 ? "Fresh" : g <= 2.0 ? "Ripening" : "Spoiling"; }
const char* classL(float l) { return isnan(l) ? "?" : l < 2 ? "Low" : l <= 5 ? "Medium" : "High"; }

const char* batchState() {
  float g = gasIndex(), l = lossPct();
  if (isnan(g) || isnan(l)) return "No batch";
  if (g > 2.0 && l > 5.0) return "SPOILING";
  if (g >= 1.3 && l >= 2.0) return "RIPE";
  return "FRESH";
}

const char* advice() {
  if (strcmp(batchState(), "SPOILING") == 0) return "Separate batch!";
  if (HAS_DOOR && doorOpen && millis() - doorOpenedAt > 300000UL) return "Close the lid";
  if (temp > 25) return "Move to shade";
  if (hum > 85) return "Let air in";
  return "Storage OK";
}

// ---------- Buzzer (never blocks the loop) ----------
//   start-up           : 1 beep            command t / c / n saved : 2 beeps
//   command b          : 3 beeps (test)    command failed          : 1 long beep
//   batch SPOILING     : 3 beeps every 30 s
//   lid open > 5 min   : 1 beep every 10 s
int beepsLeft = 0, beepMs = 150;
unsigned long beepAt = 0, alarmAt = 0;

// tone() is missing from older ESP32 board packages, so a passive buzzer gets
// its 2.7 kHz signal from the board's own PWM (ledc) instead.
void buzzer(bool on) {
  if (BUZZER_PASSIVE) {
    static bool ready = false;
    if (!ready) { ledcSetup(0, 2700, 8); ledcAttachPin(PIN_BUZZER, 0); ready = true; }
    ledcWrite(0, on ? 128 : 0);
  } else digitalWrite(PIN_BUZZER, on ? HIGH : LOW);
}

void beep(int n, int ms) { beepsLeft = n * 2; beepMs = ms; beepAt = 0; }

void runBuzzer() {
  const char* a = advice();
  bool spoiling = strcmp(a, "Separate batch!") == 0, lid = strcmp(a, "Close the lid") == 0;
  unsigned long every = spoiling ? 30000UL : lid ? 10000UL : 0;
  if (every && (alarmAt == 0 || millis() - alarmAt >= every)) { alarmAt = millis(); beep(spoiling ? 3 : 1, 150); }
  if (!every) alarmAt = 0;
  if (beepsLeft > 0 && (beepAt == 0 || millis() - beepAt >= (unsigned long)beepMs)) {
    beepAt = millis();
    buzzer(beepsLeft % 2 == 0);                               // on, off, on, off ...
    beepsLeft--;
  }
}

// ---------- Finding the sensor pins ----------
// The HX711 pulls DT low while SCK is low, and lets it go high when SCK is high.
// Only the weak internal pull resistors are used for this.
bool findHx711() {
  for (int s = 0; s < SEARCH_N; s++) {
    for (int i = 0; i < SEARCH_N; i++) pinMode(SEARCH[i], i == s ? INPUT_PULLDOWN : INPUT_PULLUP);
    delay(700);
    for (int d = 0; d < SEARCH_N; d++) {
      if (d == s || digitalRead(SEARCH[d]) == HIGH) continue;
      pinMode(SEARCH[s], INPUT_PULLUP);
      delay(5);
      bool released = digitalRead(SEARCH[d]) == HIGH;
      pinMode(SEARCH[s], INPUT_PULLDOWN);
      if (released) { pinSck = SEARCH[s]; pinDt = SEARCH[d]; return true; }
    }
  }
  return false;
}

bool findDht(bool hxFound) {
  for (int i = 0; i < SEARCH_N; i++) {
    int p = SEARCH[i];
    if (hxFound && (p == pinDt || p == pinSck)) continue;
    DHT* d = new DHT(p, DHT22);
    d->begin();
    delay(50);
    if (!isnan(d->readTemperature()) && d->readHumidity() > 0) { pinDht = p; dht = d; return true; }
    delete d;
  }
  return false;
}

void findSensors() {
  Serial.println("\nLooking for the sensors, about 10 seconds...");
  if (dht) { delete dht; dht = nullptr; }
  bool hx = findHx711();
  bool dh = findDht(hx);
  if (dh) Serial.printf("  [OK]   DHT22 on IO%d\n", pinDht);
  else    Serial.println("  [FAIL] DHT22: check +, - and out");
  if (hx) Serial.printf("  [OK]   HX711 with DT on IO%d and SCK on IO%d\n", pinDt, pinSck);
  else    Serial.printf("  [FAIL] HX711 not found, using DT IO%d and SCK IO%d: check VCC, GND, DT and SCK\n", pinDt, pinSck);
  if (!dht) { dht = new DHT(pinDht, DHT22); dht->begin(); }
  scaleChip.begin(pinDt, pinSck);
  if (HAS_DOOR) Serial.printf("  [OK]   MC-38 lid switch on IO%d (now %s)\n", PIN_DOOR,
                              digitalRead(PIN_DOOR) == HIGH ? "OPEN - close the lid to test it" : "closed");
  Serial.printf("  [OK]   Buzzer on IO%d (you heard one beep at start)\n", PIN_BUZZER);
  Serial.println("  MQ-135: watch the gas voltage below. It should change near ripe fruit\n");
}

// ---------- Reading ----------
void readSensors() {
  static unsigned long tDht = 0, tGas = 0;
  if (millis() - tDht >= 2000) {
    tDht = millis();
    float t = dht->readTemperature(), h = dht->readHumidity();
    if (!isnan(t) && !isnan(h) && h > 0) { temp = t; hum = h; dhtAt = millis(); }
    else if (millis() - dhtAt > 10000) { temp = NAN; hum = NAN; }
  }
  if (millis() - tGas >= 1000) {
    tGas = millis();
    uint32_t adc = 0;
    for (int i = 0; i < 20; i++) adc += analogRead(PIN_GAS);
    gasAdc = adc / 20.0;                                      // raw: average of 20 ADC samples
    gasV = gasAdc / 4095.0 * 3.3;                             // slide 8, without the divider
    if (gasV > 0.02 && gasV < GAS_VCC - 0.05) {
      float now = RL * (GAS_VCC - gasV) / gasV;
      rs = isnan(rs) ? now : rs * 0.8 + now * 0.2;            // smooth out the noise
    } else rs = NAN;
  }
  if (scaleChip.is_ready()) {
    float now = scaleChip.read();
    rawW = isnan(rawW) ? now : rawW * 0.7 + now * 0.3;
    rawAt = millis();
  } else if (millis() - rawAt > 5000) rawW = NAN;

  // Lid: polled every 50 ms. A new state only counts once it has held for 3 polls (150 ms),
  // so a loose wire or contact bounce is not counted as openings. Closed -> open -> closed is one
  // opening. A change is printed and sent to the database at once.
  static int stable = 0;
  if (HAS_DOOR && millis() - doorCheckAt >= 50) {
    doorCheckAt = millis();
    bool open = digitalRead(PIN_DOOR) == HIGH;                // magnet away = switch open = HIGH
    stable = (open != doorOpen) ? stable + 1 : 0;
    if (stable >= 3) {
      stable = 0;
      doorOpen = open;
      if (open) doorOpenedAt = millis(); else openingsSinceFrame++;
      frameNow = true;
      Serial.println(open ? ">> Lid OPENED" : ">> Lid CLOSED");
    }
  }
}

// ---------- Database frame (JSON, one line) ----------
void addRaw(String& s, const char* channel, float v, int decimals, bool& first) {
  s += first ? "\"" : ",\"";
  first = false;
  s += DEVICE_ID; s += "/"; s += channel; s += "\":";
  s += isnan(v) ? String("null") : String(v, decimals);
}

void sendFrame() {
  static unsigned long t = 0;
  if (!frameNow && millis() - t < FRAME_MS) return;
  t = millis();
  frameNow = false;
  String s = "{\"device_id\":\""; s += DEVICE_ID;
  s += "\",\"seq\":"; s += ++frameSeq;
  s += ",\"uptime_s\":"; s += millis() / 1000;
  s += ",\"sensors\":{";
  bool first = true;
  addRaw(s, "dht22-t", isnan(temp) ? NAN : roundf(temp * 10), 0, first);   // DHT22 data word, 0.1 C
  addRaw(s, "dht22-h", isnan(hum) ? NAN : roundf(hum * 10), 0, first);     // DHT22 data word, 0.1 % RH
  addRaw(s, "mq135", gasAdc, 1, first);                                      // ADC counts 0..4095
  addRaw(s, "hx711", rawW, 0, first);                                        // HX711 counts
  if (HAS_DOOR) addRaw(s, "mc38", doorOpen ? 1 : 0, 0, first);               // 1 = open
  s += "},\"cal\":{\"tare\":"; s += String(tareRaw, 0);
  s += ",\"scale\":"; s += String(scaleF, 4);
  s += ",\"r0\":"; s += String(r0, 3);
  s += ",\"w0\":"; s += String(w0, 1);
  s += "},\"openings\":"; s += openingsSinceFrame;
  s += ",\"open_s\":"; s += (HAS_DOOR && doorOpen) ? (millis() - doorOpenedAt) / 1000 : 0;
  s += "}";
  Serial.println(s);
  openingsSinceFrame = 0;
}

// ---------- Showing ----------
void showConsole() {                                          // every 5 seconds
  static unsigned long t = 0;
  if (millis() - t < 5000) return;
  t = millis();
  Serial.println("------------------------------------------");
  if (isnan(temp)) Serial.println("Temperature : no data, check the DHT22");
  else {
    Serial.printf("Temperature : %.1f C   (%s)\n", temp, classT(temp));
    Serial.printf("Humidity    : %.1f %%   (%s)\n", hum, classH(hum));
  }
  if (isnan(rawW)) Serial.println("Weight      : no data, check the HX711");
  else if (scaleF == 0) Serial.printf("Weight      : raw %.0f   (send t, then c)\n", rawW);
  else Serial.printf("Weight      : %.1f g\n", grams());
  Serial.printf("Gas         : %.3f V\n", gasV);
  if (w0 > 0 && r0 > 0) {
    Serial.printf("Gas index   : %.2f   (%s)\n", gasIndex(), classG(gasIndex()));
    Serial.printf("Weight lost : %.2f %%   (%s)\n", lossPct(), classL(lossPct()));
  }
  if (HAS_DOOR) Serial.printf("Lid         : %s\n", doorOpen ? "OPEN" : "closed");
  Serial.printf("Batch state : %s\n", batchState());
  Serial.printf("Advice      : %s\n", advice());
}

// ---------- Lid test (command l) ----------
// For 20 s, every free pin gets its pull-up and is read twice a second. A pin that reads LOW is
// connected to GND, so moving the magnet on and off the MC-38 shows which pin its wire is on.
const int FREE_PINS[] = {2, 4, 5, 12, 13, 14, 15, 16, 17, 18, 19, 21, 22, 23, 26, 27, 32, 33};
const int FREE_N = sizeof(FREE_PINS) / sizeof(FREE_PINS[0]);

bool pinInUse(int p) {
  return p == pinDht || p == pinDt || p == pinSck || p == PIN_BUZZER || p == PIN_GAS;
}

void lidTest() {
  Serial.println(">> Lid test for 20 s. Put the magnet on the switch, take it off, repeat.");
  Serial.printf(">> The switch must be on IO%d (D11). Pins in use by other sensors are skipped.\n", PIN_DOOR);
  for (int i = 0; i < FREE_N; i++) if (!pinInUse(FREE_PINS[i])) pinMode(FREE_PINS[i], INPUT_PULLUP);
  delay(20);
  String before = "-";
  unsigned long end = millis() + 20000UL;
  while (millis() < end) {
    String low = "";
    for (int i = 0; i < FREE_N; i++) {
      int p = FREE_PINS[i];
      if (!pinInUse(p) && digitalRead(p) == LOW) { low += " IO"; low += p; }
    }
    if (low != before) {
      if (low.length()) Serial.printf(">> At GND now:%s%s\n", low.c_str(),
                                      low.indexOf("IO23") >= 0 ? "   <- lid switch CLOSED on the right pin" : "");
      else Serial.println(">> At GND now: none (switch open, or not connected)");
      before = low;
    }
    delay(500);
  }
  Serial.println(">> Lid test done. If no pin ever showed, the switch never closed: check its wires,");
  Serial.println(">> or touch a wire from D11 straight to GND to test the board.");
  pinMode(PIN_DOOR, INPUT_PULLUP);
}

// ---------- Commands ----------
void commands() {
  if (!Serial.available()) return;
  char c = Serial.read();
  if (c == 'p') { findSensors(); return; }
  if (c == 'l') { lidTest(); return; }
  if (c == 'b') { Serial.printf(">> Buzzer test on IO%d: 3 beeps\n", PIN_BUZZER); beep(3, 150); return; }
  if (c != 't' && c != 'c' && c != 'n') return;
  if (!scaleChip.wait_ready_timeout(1000)) { Serial.println(">> HX711 is not answering"); beep(1, 600); return; }
  float raw = scaleChip.read_average(20);
  rawW = raw;
  if (c == 't') {
    tareRaw = raw;
    store.putFloat("tare", raw);
    Serial.println(">> Tare saved. Now put 500 g on the tray and send c");
    beep(2, 150);
  } else if (c == 'c') {
    float s = (raw - tareRaw) / CAL_WEIGHT;
    if (fabs(s) < 1) { Serial.println(">> No weight detected. Put 500 g on the tray"); beep(1, 600); return; }
    scaleF = s;
    store.putFloat("scale", s);
    Serial.println(">> Scale saved. Now put the produce on the tray and send n");
    beep(2, 150);
  } else {
    if (isnan(grams()) || grams() < 20) { Serial.println(">> Do t and c first, then put the produce on the tray"); beep(1, 600); return; }
    if (isnan(rs)) { Serial.println(">> No gas signal. Check the MQ-135 wires"); beep(1, 600); return; }
    w0 = grams();
    r0 = rs;
    store.putFloat("w0", w0);
    store.putFloat("r0", r0);
    Serial.printf(">> New batch started at %.1f g\n", w0);
    beep(2, 150);
  }
}

void setup() {
  Serial.begin(115200);
  delay(1500);                                                // the DHT22 needs time after power-on
  Serial.println("\nFresh Produce Spoilage Predictor - Group 5");
  pinMode(PIN_BUZZER, OUTPUT);
  buzzer(true); delay(120); buzzer(false);                    // start-up beep
  if (HAS_DOOR) pinMode(PIN_DOOR, INPUT_PULLUP);              // closed = LOW (to GND), open = HIGH
  findSensors();
  store.begin("console", false);
  tareRaw = store.getFloat("tare", 0);
  scaleF  = store.getFloat("scale", 0);
  w0      = store.getFloat("w0", 0);
  r0      = store.getFloat("r0", 0);
  if (HAS_DOOR) doorOpen = digitalRead(PIN_DOOR) == HIGH;
  Serial.printf("Device %s: one database frame every %lu ms\n", DEVICE_ID, FRAME_MS);
  Serial.println("Commands: t = tare, c = calibrate, n = new batch, p = find pins, b = buzzer test, l = lid test");
}

void loop() {
  commands();
  readSensors();
  sendFrame();
  showConsole();
  runBuzzer();
}
