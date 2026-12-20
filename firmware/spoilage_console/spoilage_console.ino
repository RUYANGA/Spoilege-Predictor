/*
  Fresh Produce Spoilage Predictor - Group 5
  CONSOLE VERSION: shows everything in the Serial Monitor and on the LCD.
  No WiFi: the laptop reads the records over USB (python manage.py read_serial).

  Board: "WEMOS D1 R32"
  Parts: DHT22, HX711 + 5 kg load cell, MQ-135, 16x2 I2C LCD, MC-38 reed switch, active buzzer
  Fixed wiring (see the "Spoilage box wiring" guide):
    MQ-135 AO -> IO34 (VCC on 3.3V, never 5V)   MC-38 -> IO23 and GND (no power wire)
    Buzzer +  -> IO25, buzzer - -> GND           LCD SDA/SCL, DHT22, HX711: found automatically
  Libraries: "DHT sensor library" (Adafruit), "HX711 Arduino Library" (Bogdan Necula),
             "LiquidCrystal I2C" (Frank de Brabander)

  MQ-135: no resistors are used, so its VCC must be on 3.3V, NEVER 5V.

  Serial Monitor at 115200. Send one letter:
    t = tare (empty tray)       c = calibrate (500 g on the tray)
    n = new batch (produce on the tray)      p = find the sensor pins again
    b = buzzer test (3 beeps)

  Output
    Every 5 s : a readable block for people (Temperature, Humidity, Weight, Gas, ...).
    Every 2 s : one JSON frame for the database. Every sensor channel has a unique id
                "<DEVICE_ID>/<channel>" and sends its RAW value; the board's calibration
                constants travel with it so the server applies the same formulas:
      {"device_id":"box-01","seq":12,"uptime_s":24,
       "sensors":{"box-01/dht22-t":245,"box-01/dht22-h":705,"box-01/mq135":560.4,
                  "box-01/hx711":85620,"box-01/mc38":0},
       "cal":{"tare":1406,"scale":167.2,"r0":61.8,"w0":1508},"openings":0,"open_s":0}
*/
#include <Preferences.h>
#include <Wire.h>
#include <DHT.h>
#include <HX711.h>
#include <LiquidCrystal_I2C.h>

// ---------- identity and data rate ----------
const char* DEVICE_ID = "box-01";                  // unique per box; prefixes every sensor id
const unsigned long FRAME_MS = 2000;               // one record every 2 s (DHT22 cannot go faster)

// ---------- MC-38 lid switch (4th sensor) and buzzer ----------
// The switch goes between IO23 and GND, the buzzer between IO25 (+) and GND (-).
// Neither pin is in the pin searches below, so the searches never disturb them.
// Set HAS_DOOR to false only if the switch is not fitted (an empty IO23 reads "open").
const bool HAS_DOOR = true;
const int PIN_DOOR = 23;
const int PIN_BUZZER = 25;                         // buzzer + on IO25, - on GND
// Active buzzer (beeps by itself on 3.3 V, the usual kit part): false.
// Passive buzzer (only clicks when given 3.3 V): true, so the board plays a 2.7 kHz tone.
const bool BUZZER_PASSIVE = false;

const int PIN_GAS = 34;
int pinDht = 26, pinDt = 16, pinSck = 17;          // used if the search below finds nothing
const int SEARCH[] = {26, 17, 16, 27, 14, 4, 13, 19, 18};   // never IO23 (lid) or IO25 (buzzer)
const int SEARCH_N = 9;

const float GAS_VCC = 3.3;                         // MQ-135 supply voltage
const float RL = 10.0;                             // kOhm, slide 8 (cancels out in the index)
const float CAL_WEIGHT = 500.0;                    // grams

DHT* dht = nullptr;
HX711 scaleChip;

// The LCD normally uses SDA = IO21 and SCL = IO22. Other pins are tried too.
const int LCD_PINS[] = {21, 22, 27, 14, 4, 13, 19, 18, 32, 33};
const int LCD_PINS_N = 10;
LiquidCrystal_I2C* lcd = nullptr;
uint8_t lcdAddr = 0;
char lcdStatus[64] = "not checked";

Preferences store;

float tareRaw = 0, scaleF = 0, r0 = 0, w0 = 0;     // saved, so a restart does not lose them
float temp = NAN, hum = NAN, rawW = NAN, gasV = NAN, gasAdc = NAN, rs = NAN;
unsigned long dhtAt = 0, rawAt = 0;

// lid
bool doorOpen = false;
unsigned long doorOpenedAt = 0, doorCheckAt = 0;
int openingsSinceFrame = 0;
unsigned long frameSeq = 0;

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

void buzzer(bool on) {
  if (BUZZER_PASSIVE) { if (on) tone(PIN_BUZZER, 2700); else noTone(PIN_BUZZER); }
  else digitalWrite(PIN_BUZZER, on ? HIGH : LOW);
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

// ---------- Finding the LCD ----------
bool i2cFound(uint8_t addr) { Wire.beginTransmission(addr); return Wire.endTransmission() == 0; }

// The LCD board pulls SDA and SCL high. A pin that stays high against the weak
// internal pull-down has a powered device on it.
bool pulledHigh(int p) {
  pinMode(p, INPUT_PULLDOWN);
  delay(2);
  return digitalRead(p) == HIGH;
}

bool tryLcd(int sda, int scl) {
  Wire.begin(sda, scl);
  delay(5);
  for (int i = 0; i < 16; i++) {
    uint8_t addr = i < 8 ? 0x27 - i : 0x3F - (i - 8);       // 0x27..0x20, then 0x3F..0x38
    if (!i2cFound(addr)) continue;
    if (lcd) delete lcd;
    lcd = new LiquidCrystal_I2C(addr, 16, 2);
    lcd->init();
    lcd->backlight();
    lcdAddr = addr;
    snprintf(lcdStatus, sizeof lcdStatus, "OK, SDA = IO%d, SCL = IO%d, address 0x%02X", sda, scl, addr);
    return true;
  }
  return false;
}

bool findLcd() {
  int high[LCD_PINS_N], n = 0;
  for (int i = 0; i < LCD_PINS_N; i++) {
    int p = LCD_PINS[i];
    if (p == pinDht || p == pinDt || p == pinSck) continue;
    if (pulledHigh(p)) high[n++] = p;
  }
  for (int a = 0; a < n; a++)
    for (int b = 0; b < n; b++)
      if (a != b && tryLcd(high[a], high[b])) return true;
  if (n == 0)      snprintf(lcdStatus, sizeof lcdStatus, "no power or no wires. Check VCC, GND, SDA, SCL");
  else if (n == 1) snprintf(lcdStatus, sizeof lcdStatus, "only one wire works (IO%d). Check the other", high[0]);
  else             snprintf(lcdStatus, sizeof lcdStatus, "wires on IO%d, IO%d, but no answer. Check GND", high[0], high[1]);
  return false;
}

// If the LCD is missing, look again every 10 s. If it is unplugged, notice it.
void watchLcd() {
  static unsigned long t = 0;
  if (millis() - t < (lcd ? 2000UL : 10000UL)) return;
  t = millis();
  if (lcd && !i2cFound(lcdAddr)) {
    delete lcd;
    lcd = nullptr;
    snprintf(lcdStatus, sizeof lcdStatus, "disconnected");
  } else if (!lcd && findLcd()) Serial.printf(">> LCD %s\n", lcdStatus);
}

void findSensors() {
  Serial.println("\nLooking for the sensors, about 10 seconds...");
  if (dht) { delete dht; dht = nullptr; }
  bool hx = findHx711();
  bool dh = findDht(hx);
  if (dh) Serial.printf("  [OK]   DHT22 on IO%d\n", pinDht);
  else    Serial.println("  [FAIL] DHT22: check +, - and out");
  if (hx) Serial.printf("  [OK]   HX711 with DT on IO%d and SCK on IO%d\n", pinDt, pinSck);
  else    Serial.println("  [FAIL] HX711: check VCC, GND, DT and SCK");
  if (!dht) { dht = new DHT(pinDht, DHT22); dht->begin(); }
  scaleChip.begin(pinDt, pinSck);
  if (lcd) { delete lcd; lcd = nullptr; }
  Serial.printf(findLcd() ? "  [OK]   LCD %s\n" : "  [FAIL] LCD: %s\n", lcdStatus);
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

  // Lid: polled every 50 ms (debounce). Closed -> open -> closed counts as one opening.
  if (HAS_DOOR && millis() - doorCheckAt >= 50) {
    doorCheckAt = millis();
    bool open = digitalRead(PIN_DOOR) == HIGH;                // magnet away = switch open = HIGH
    if (open && !doorOpen) { doorOpen = true; doorOpenedAt = millis(); }
    else if (!open && doorOpen) { doorOpen = false; openingsSinceFrame++; }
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
  if (millis() - t < FRAME_MS) return;
  t = millis();
  String s = "{\"device_id\":\""; s += DEVICE_ID;
  s += "\",\"seq\":"; s += ++frameSeq;
  s += ",\"uptime_s\":"; s += millis() / 1000;
  s += ",\"sensors\":{";
  bool first = true;
  addRaw(s, "dht22-t", isnan(temp) ? NAN : roundf(temp * 10), 0, first);   // DHT22 data word, 0.1 °C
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
  Serial.printf("LCD         : %s\n", lcdStatus);
  Serial.printf("Batch state : %s\n", batchState());
  Serial.printf("Advice      : %s\n", advice());
}

void line(int row, const char* s) {
  char b[17];
  snprintf(b, sizeof b, "%-16s", s);
  lcd->setCursor(0, row);
  lcd->print(b);
}

void showLcd() {                                              // a new page every 3 seconds
  static unsigned long t = 0;
  static int page = 0;
  if (!lcd || millis() - t < 3000) return;
  t = millis();
  char a[24], b[24];
  if (page == 0) {
    if (isnan(temp)) snprintf(a, sizeof a, "Check DHT22");
    else snprintf(a, sizeof a, "T:%.1fC H:%.0f%%", temp, hum);
    snprintf(b, sizeof b, "%s", advice());
  } else if (page == 1) {
    if (isnan(rawW)) snprintf(a, sizeof a, "Check HX711");
    else if (scaleF == 0) snprintf(a, sizeof a, "Scale: do t, c");
    else snprintf(a, sizeof a, "Weight:%.0fg", grams());
    if (isnan(lossPct())) snprintf(b, sizeof b, "Lost: no batch");
    else snprintf(b, sizeof b, "Lost:%.1f%%", lossPct());
  } else {
    if (isnan(gasIndex())) snprintf(a, sizeof a, "Gas:%.2fV", gasV);
    else snprintf(a, sizeof a, "Gas index:%.2f", gasIndex());
    snprintf(b, sizeof b, "State:%s", batchState());
  }
  line(0, a);
  line(1, b);
  page = (page + 1) % 3;
}

// ---------- Commands ----------
void commands() {
  if (!Serial.available()) return;
  char c = Serial.read();
  if (c == 'p') { findSensors(); return; }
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
  if (lcd) { line(0, "Spoilage box"); line(1, "Group 5"); }
  store.begin("console", false);
  tareRaw = store.getFloat("tare", 0);
  scaleF  = store.getFloat("scale", 0);
  w0      = store.getFloat("w0", 0);
  r0      = store.getFloat("r0", 0);
  if (HAS_DOOR) doorOpen = digitalRead(PIN_DOOR) == HIGH;
  Serial.printf("Device %s: one database frame every %lu ms\n", DEVICE_ID, FRAME_MS);
  Serial.println("Commands: t = tare, c = calibrate, n = new batch, p = find pins, b = buzzer test");
}

void loop() {
  commands();
  readSensors();
  sendFrame();
  showConsole();
  watchLcd();
  showLcd();
  runBuzzer();
}
