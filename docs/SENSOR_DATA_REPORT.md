# Fresh Produce Spoilage Predictor: Sensor Data Report

**Group 5 · Assignment Three: prototype step one, data collection, calibration and visualisation**

This report explains how the storage-box prototype collects data from its sensors, converts raw signals into
units, calibrates them against references, stores them with a shared timestamp, and shows them on one graph.

---

## 1. Requirement checklist

| # | Requirement | How it is met | Where to check |
|---|---|---|---|
| 1 | Step one of the prototype runs | ESP32 (WEMOS D1 R32) with DHT22, MQ-135, HX711 + load cell, MC-38 and LCD. Records reach the Django server over USB. | Dashboard, **Device & API** page |
| 2 | Data from 4 different sensors | DHT22 (temperature **and** humidity), MQ-135 (gas), HX711 load cell (weight), MC-38 (lid) | **Sensors & calibration** page, sensor table |
| 3 | Raw data converted to meaningful units | Raw ADC counts, HX711 counts and DHT22 data words are converted to °C, % RH, gas index (R0/Rs), grams and % weight loss | Section 3; table columns *Raw → Converted* |
| 4 | Conversion formulas documented | Every formula with its constants | Section 3; the *Conversion formulas* card in the app |
| 5 | Each sensor identified, with a unique id; multi-sensor modules produce separately | Every channel has an id `<device>/<channel>`; the DHT22 sends two channels (`dht22-t`, `dht22-h`) | Section 2 |
| 6 | Calibration against a documented reference | Board-level calibration (tare + 500 g, R0 in clean air) and server-level reference correction (one- or two-point) with a stored history of every reference used | Section 4; *Calibration history* table |
| 7 | Mapped to a local database with the same timestamp | SQLite: one `Reading` per frame (one timestamp), one `Measurement` per sensor linked to it | Section 5 |
| 8 | At least 10,000 records under changing conditions | One frame every 2 s (≈ 1,800 records per hour). The collection plan changes each sensor's environment. Progress bar in the app | Section 6; *Data collection* card |
| 9 | Multi-line graph, each sensor on its own series/axis, synchronised timestamps, adjustable view | **Sensor graph** page: one Chart.js line graph, one series and one y-axis per sensor, shared time axis, time-range presets, custom window, drag-to-zoom, normalised view | Section 7 |

---

## 2. Sensors and identifiers

The box sends one JSON **frame** every 2 s over USB. Every sensor channel inside it is named by a unique id
`<DEVICE_ID>/<channel>`, so several boxes can share the database (`box-01/…`, `box-02/…`).

| Sensor id | Module | Measures | Raw signal | Unit after conversion | ESP32 pin |
|---|---|---|---|---|---|
| `box-01/dht22-t` | DHT22 | Temperature | 16-bit data word, 0.1 °C steps | °C | auto-detected (IO26 by default) |
| `box-01/dht22-h` | DHT22 | Relative humidity | 16-bit data word, 0.1 % RH steps | % RH | same wire as above |
| `box-01/mq135` | MQ-135 | VOC / ripening gases | ADC counts 0–4095 (mean of 20 samples) | gas index R0/Rs | IO34 (ADC1) |
| `box-01/hx711` | HX711 + 5 kg load cell | Weight | 24-bit HX711 counts | g, and % weight loss | DT/SCK auto-detected (IO16/IO17 by default) |
| `box-01/mc38` | MC-38 reed switch | Lid open/closed | GPIO level with pull-up | 0 = closed, 1 = open | IO23 (other wire to GND) |

An active buzzer on IO25 (+) and GND (−) is an output, not a sensor. It beeps once at start-up, twice when
`t`, `c` or `n` is saved, three times on the `b` test command, three times every 30 s while a batch is spoiling,
and once every 10 s while the lid has been open for more than 5 minutes.

The DHT22 contains two sensors. They are stored as **two separate channels** with their own ids, raw values and
calibrations, so each produces its own data series.

Example frame (one line on the serial port):

```json
{"device_id":"box-01","seq":812,"uptime_s":1624,
 "sensors":{"box-01/dht22-t":245,"box-01/dht22-h":705,"box-01/mq135":560.4,
            "box-01/hx711":85620,"box-01/mc38":0},
 "cal":{"tare":1406,"scale":167.2,"r0":61.8,"w0":1508.0},"openings":0,"open_s":0}
```

`cal` carries the board's own calibration constants, so the server converts the raw values with exactly the
same numbers the board uses for its LCD.

---

## 3. Conversion formulas (raw → units)

Constants: ADC resolution 12 bit (0–4095), ADC full scale 3.3 V (11 dB attenuation), MQ-135 supply 3.3 V without
a divider, MQ-135 load resistor RL = 10 kΩ.

| Quantity | Formula | Notes |
|---|---|---|
| Temperature | `T [°C] = raw / 10` | DHT22 word in 0.1 °C steps, bit 15 = sign |
| Relative humidity | `RH [%] = raw / 10` | DHT22 word in 0.1 % RH steps |
| Gas: voltage | `V = raw / 4095 × 3.3` | raw = mean of 20 ADC samples (noise reduction) |
| Gas: sensor resistance | `Rs = RL × (3.3 − V) / V` | voltage divider formed by Rs and RL |
| Gas: index | `gas index = R0 / Rs` | R0 = Rs in clean air at batch start. Fresh air = 1.0; rises as ripening gases lower Rs |
| Weight | `W [g] = (raw − tare) / scale` | tare = raw with the empty tray |
| Scale factor | `scale = (raw₅₀₀ − tare) / 500 g` | raw₅₀₀ = raw with the 500 g reference on the tray |
| Weight loss | `loss [%] = (W0 − W) / W0 × 100` | W0 = weight when the batch starts |
| Lid | `open = raw` | pull-up input: switch closed (magnet near) = 0, open = 1 |
| Reference correction (all) | `calibrated = gain × converted + offset` | from the last reference calibration (Section 4) |

**Classification thresholds (from the project slides):**

| Quantity | Classes |
|---|---|
| Temperature | Cool < 15 °C ≤ Room ≤ 25 °C < Warm |
| Humidity | Dry < 60 % ≤ Normal ≤ 85 % < Humid |
| Gas index | Fresh < 1.3 ≤ Ripening ≤ 2.0 < Spoiling |
| Weight loss | Low < 2 % ≤ Medium ≤ 5 % < High |
| Lid | Closed; Opened often (> 5 openings per hour); Left open (30 s or more, sends an alert) |

The server keeps the **raw value, the converted value, the calibrated value and the intermediate steps**
(for the MQ-135: volts, Rs and R0) for every measurement. This makes every conversion traceable.

---

## 4. Calibration

Calibration happens at two levels.

### 4.1 On the board (commands sent through the USB reader)

| Command | Step | Reference |
|---|---|---|
| `t` | Tare: raw value with the **empty tray** is stored as `tare` | Empty tray = 0 g |
| `c` | Span: raw value with a **known 500 g mass** sets `scale` | 500 g reference mass (sealed 500 g pack, checked on a kitchen scale) |
| `n` | New batch: stores `W0` (starting weight) and `R0` (MQ-135 Rs in clean air) | Clean outdoor air = gas index 1.0 |

The values are saved in the ESP32's flash memory, so they survive a restart.

### 4.2 On the server (correction against a reference instrument)

On the **Sensors & calibration** page an admin puts a reference instrument next to a sensor and enters the
reference value. If the sensor reading is left empty, the server uses that sensor's own average over the last
60 s (uncorrected).

* **One point:** `gain = 1`, `offset = reference − reading`. Corrects a constant bias (drift).
* **Two points:** `gain = (ref₂ − ref₁) / (read₂ − read₁)`, `offset = ref₁ − gain × read₁`. Corrects bias and slope.

Every calibration is stored with its date, the person, the reference instrument and both readings. New records
are corrected from that moment on; older records keep the values they were stored with.

### 4.3 Reference per sensor

| Sensor | Reference used | Method | Expected accuracy of the sensor |
|---|---|---|---|
| `dht22-t` | Calibrated digital thermometer placed next to the DHT22 (second point: ice-water bath at 0 °C) | One- or two-point | ±0.5 °C |
| `dht22-h` | Calibrated hygrometer, or saturated-salt test (NaCl slurry in a closed jar = 75 % RH after 6–8 h) | One-point offset | ±2–5 % RH |
| `mq135` | Clean outdoor air (index 1.0, set with `n`); check with a ripe banana in the closed box | Baseline (R0) | relative measure, not ppm |
| `hx711` | Empty tray (0 g) and 500 g mass on the board; second mass (e.g. 1 kg pack) checked on the server | Two-point | about ±1 g after calibration |
| `mc38` | Lid physically open / closed | Functional check | digital |

### 4.4 Calibration record (fill in during the session)

| Date / time | Sensor | Reference (instrument, value) | Sensor reading | Correction | Done by |
|---|---|---|---|---|---|
| | `dht22-t` | | | | |
| | `dht22-h` | | | | |
| | `mq135` | | | | |
| | `hx711` | | | | |
| | `mc38` | | | | |

The same information is kept automatically in the app's *Calibration history* table.

---

## 5. Local database (shared timestamp)

SQLite database `db.sqlite3`, managed by Django.

```
Device (box-01)
 └── Sensor            sensor_id (unique), model, quantity, unit, raw_unit, gain, offset, reference, calibrated_at
Batch (produce in the box)
 └── Reading           ts  ← ONE timestamp per frame
      │                temp_c, humidity, gas_index, weight_g, weight_loss_pct, door_open, door_class
      └── Measurement  sensor → Sensor, raw, value (converted), calibrated, detail (volts, Rs, R0 …)
Calibration            sensor, reference_name, reference/reading pairs, gain, offset, created_at, created_by
```

* Every frame from the board becomes **one `Reading` row with one timestamp**. Each sensor's value in that frame
  becomes a `Measurement` row linked to it, so all sensors of a frame share the same timestamp.
* The timestamp is the server's clock (Africa/Kigali) when the frame arrives over USB. The board has no internet
  time when it runs without WiFi, so its `seq` and `uptime_s` are kept for ordering.
* **Export:** *Sensors & calibration → Export CSV* (or *Sensor graph → Export this range*) gives one row per record.
  For every sensor id it has the raw, converted and calibrated value, plus the timestamp.

---

## 6. Collecting 10,000 records

At one frame every 2 s the box stores **≈ 30 records per minute, ≈ 1,800 per hour**: 10,000 records take about
**5.5 hours**. The *Data collection* card shows the count, the rate and the time left.

To make the data meaningful, each sensor's environment is changed during collection:

| Phase | Duration | What to change | Expected effect |
|---|---|---|---|
| 1. Baseline | 45 min | Box closed, room conditions, produce on the tray | Stable values; reference for all sensors |
| 2. Warm | 45 min | Box in the sun, or near a heater / warm lamp | Temperature ↑, humidity ↓ |
| 3. Cool | 45 min | Ice pack in the box, or box near a fridge | Temperature ↓, humidity ↑ |
| 4. Humid | 30 min | Damp cloth or bowl of warm water in the box | Humidity ↑ towards > 85 % |
| 5. Gas | 45 min | Ripe or overripe banana, or a drop of alcohol on cotton, near the MQ-135 | Gas index ↑ (Ripening → Spoiling) |
| 6. Weight | 30 min | Add and remove known masses; remove a piece of produce | Weight steps, weight-loss % changes |
| 7. Lid | 15 min | Open and close the lid several times; leave it open > 30 s once | Lid series 0/1, "Opened often", "Left open" |
| 8. Recovery | rest | Back to room conditions, box closed | Values return towards the baseline |

Record the start time of each phase. On the graph, each phase can then be zoomed into and explained.

---

## 7. Visualisation

**Sensor graph** page (`/sensors/graph/`):

* **Graph type:** one multi-line time-series graph (Chart.js line chart with a time axis).
* **Mapping:** each sensor has its own series and its own y-axis in its real unit: temperature (°C, left),
  humidity (% RH, right), gas index (R0/Rs, right), weight (g, left), and the lid as a stepped 0/1 line at the
  bottom. The colour of each axis matches its line.
* **Synchronised timestamps:** all series use the same `Reading.ts`, so one vertical position is the same moment
  for every sensor, and the tooltip lists all sensors at that moment.
* **Viewing area:** presets (10 min, 1 h, 6 h, 24 h, All), a custom From/To window, drag-to-zoom on the graph,
  *Reset zoom*, and a legend to hide or show sensors (the axes re-fit).
* **Normalised view:** every series is scaled to 0–100 % of its range in view. This puts all sensors clearly on
  a single scale to compare their shapes; the tooltip still shows the real values.
* **Large ranges:** long windows are averaged into at most 1,500 points per series. The page says how many records
  each point averages, so the graph stays readable even with 10,000+ records.
* **Live:** in a preset window the graph updates every 5 s. A zoomed or custom window stays fixed.

---

## 8. How to run

```bash
./scripts/run.sh                                                   # terminal 1: server, http://127.0.0.1:8001
sg dialout -c "./scripts/read_serial.sh --batch C --produce tomato"  # terminal 2: USB reader
```

1. Upload `firmware/spoilage_console/spoilage_console.ino` to the WEMOS D1 R32 (Arduino IDE, 115200 baud).
2. Close the Arduino Serial Monitor and start the reader. Type `t`, `c`, `n` in the reader as in Section 4.1.
3. Calibrate temperature and humidity against the references on the **Sensors & calibration** page.
4. Follow the collection plan (Section 6) until the progress bar reaches 10,000.
5. Open **Sensor graph**, zoom into each phase, and export the CSV.
