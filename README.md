# Fresh Produce Spoilage Predictor — Group 5

Full-stack Django system for the IoT storage box. An ESP32 with four sensors posts
one reading per minute. The server stores it, predicts how many days each batch
has left, and shows a live sell-first dashboard with alerts.

```
ESP32 (DHT22 · MQ-135 · HX711 · MC-38)  ──WiFi / JSON──▶  Django API  ──▶  SQLite
                                                              │
                                     Dashboard ◀── prediction + rules C1–C5 + alerts
```

## 1. Run it (Windows)

1. Install **Python 3.10 or newer** from python.org. Tick **"Add Python to PATH"** during install.
2. Unzip this folder and double-click **`scripts/run.bat`**.
   On the first run it creates a virtual environment, installs Django, builds the
   database and loads demo data.
3. Open **http://127.0.0.1:8000** in your browser.
4. To see live data arriving, double-click **`scripts/simulate.bat`**. It acts like the ESP32
   and posts readings every 5 seconds. Keep both windows open.

## 1. Run it (Mac / Linux)

```bash
chmod +x scripts/run.sh scripts/simulate.sh
./scripts/run.sh         # terminal 1: server on http://127.0.0.1:8000
./scripts/simulate.sh    # terminal 2: fake ESP32
```

If port 8000 is already in use, pick another one: `PORT=8080 ./scripts/run.sh` and
`PORT=8080 ./scripts/simulate.sh`.

## Manual setup (any system)

```bash
python -m venv venv
venv\Scripts\activate            # Windows   (Mac/Linux: source venv/bin/activate)
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_demo --reset
python manage.py runserver 0.0.0.0:8000
```

**Accounts:** every page needs a login. Open the dashboard, click **Create one** and register.
The **first account you create becomes the admin**. Admins get a **Users** page where they can:

* **add** users (with a password and a role), **edit** their details, and **reset** their password;
* **activate / deactivate** accounts (deactivated users can't log in, their history is kept);
* **make admin / change to user**, and **delete** accounts;
* search, filter (admins, users, deactivated), sort and page through users, and select several users
  to activate, deactivate, change role or delete them in one go.

You can't change your own role or status or delete yourself, and the last active admin can't be removed.
Everyone can edit their details and password under **My profile**. The ESP32 endpoint
(`/api/readings/`) does not need a login; it uses the API key.

## 2. Pages

| Page | What it shows |
|---|---|
| **Dashboard** | KPIs, sell-first list ranked by days left, gas-index trend for every batch, latest alerts. Refreshes every 5 s. |
| **Batches** | All batches (in storage / sold / spoiled), plus a form to register a new batch. Each batch can be edited; admins can delete one that is not receiving data. |
| **Readings** | Every saved record, filtered by batch and time. Admins can move readings to another batch or delete them. Measured values cannot be edited. |
| **Batch detail** | Predicted days left versus the baseline, class of each sensor, temperature/humidity chart, gas index and weight-loss charts with thresholds, rules C1–C5 that apply, alerts. Buttons: *Mark sold*, *Mark spoiled*. |
| **Alerts** | Spoilage, "1 day left", lid open, opened often. You can resolve them one by one or all at once, and reopen them. Admins can delete them. |
| **Device & API** | Box status (online/offline, IP, records), the lines to paste into the firmware, and the API reference. Admins can add and edit boxes, and delete a box that has no readings. |

## 3. Connect the real ESP32

1. Laptop and ESP32 must be on the **same WiFi**.
2. Start the server with `runserver 0.0.0.0:8000` (`scripts/run.bat` already does this).
3. Find the laptop IP: `ipconfig` on Windows (IPv4 Address), e.g. `192.168.1.50`.
4. Open `firmware/spoilage_box/spoilage_box.ino` in the Arduino IDE and set:
   ```cpp
   const char* SERVER_URL = "http://192.168.1.50:8000/api/readings/";
   const char* API_KEY    = "group5-esp32-key";
   const char* BATCH_ID   = "B";        // same code as on the Batches page
   ```
5. Install the libraries *DHT sensor library* (Adafruit), *HX711* (Bogdan Necula) and *ArduinoJson*,
   select **DOIT ESP32 DEVKIT V1**, then upload.
6. In the Serial Monitor (115200 baud): `t` = tare with the empty tray, `c` = calibrate with 500 g,
   `n` = new batch (saves W₀ and R₀). Let the MQ-135 warm up for 24 h before typing `n`.
7. If Windows Firewall asks, allow Python on **private networks**, or the ESP32 cannot reach the server.

### Or read the ESP32 over USB (no WiFi)

The firmware also prints each one-minute record on the serial port. With the ESP32 plugged
into the laptop, run this in a second terminal next to the server:

```bash
./scripts/read_serial.sh                 # Linux: finds the port and the batch used last
python manage.py read_serial --port COM3 # Windows
```

On Linux, allow your user to open the port once: `sudo usermod -aG dialout $USER`, then log out
and back in. Close the Arduino Serial Monitor first; type `t`, `c`, `n` or `s` + Enter in the
reader to send those commands to the ESP32. If the ESP32 is also on WiFi, use one route only,
or every record is stored twice.

### Sensor data, calibration and the 10,000-record collection

Use `firmware/spoilage_console/spoilage_console.ino` (USB, no WiFi). Every 2 s it sends one frame with a unique id
per sensor (`box-01/dht22-t`, `box-01/dht22-h`, `box-01/mq135`, `box-01/hx711`, `box-01/mc38`) and the raw values.
The server converts and calibrates them and stores every sensor with the frame's timestamp.
Wiring: MQ-135 AO on IO34 (powered from 3.3 V), MC-38 between IO23 and GND, buzzer + on IO25 and − on GND.
Board commands (type them into the `read_serial` terminal): `t` tare, `c` calibrate with 500 g, `n` new batch,
`p` find the pins again, `b` buzzer test.

* **Sensors & calibration** page: ids, raw → converted → calibrated values, formulas, reference calibration and
  its history, progress towards 10,000 records, CSV export.
* **Sensor graph** page: all sensors on one multi-line graph with a shared time axis, zoom and a normalised view.
* Full write-up (formulas, references, database, collection plan): [docs/SENSOR_DATA_REPORT.md](docs/SENSOR_DATA_REPORT.md).

### Wiring

| Part | Pin | ESP32 |
|---|---|---|
| DHT22 | DATA | GPIO 4 (3.3 V) |
| MQ-135 | AO | GPIO 34 through a 10 kΩ / 20 kΩ divider (sensor on 5 V) |
| HX711 | DT / SCK | GPIO 16 / GPIO 17 |
| MC-38 | 2 wires | GPIO 27 and GND |
| Buzzer · green LED · red LED | + | GPIO 25 · 32 · 33 (each LED with a 220 Ω resistor) |

## 4. API

| Method | Path | Notes |
|---|---|---|
| POST | `/api/readings/` | Header `X-API-KEY`. Body: one JSON record, or a list of buffered records. |
| GET | `/api/status/` | KPIs, active batches with predictions (sell-first order), open alerts. |
| GET | `/api/batches/<id>/series/?hours=24\|72\|all` | Time series for one batch's charts. |
| GET | `/api/overview/` | Gas-index trend of every active batch. |

Example record:
```json
{"device_id":"box-01","batch_id":"B","produce":"tomato","temp_c":27.0,"humidity":82,
 "gas_index":1.25,"weight_g":1962,"weight_loss_pct":1.9,"openings":1,"open_seconds":40,
 "door_class":"Closed","ts":1781700000}
```
Required fields are `batch_id`, `temp_c`, `humidity` and `gas_index`. `ts` is optional (Unix time); without it the server uses the time it received the record.

## 5. How the prediction works

* **Level 1 classes** for each sensor use the thresholds from the slides
  (Cool/Room/Warm, Dry/Normal/Humid, Fresh/Ripening/Spoiling, Low/Medium/High loss, Closed/Opened often/Left open).
* **Level 2 batch state:** *Fresh → keep*, *Ripe → sell first*, *Spoiling → sell today*.
  Spoiling requires gas **and** weight loss together (rule C1).
* **Days left**
  * *Trend model* (default): from the last 24 h it calculates the gas rate and the weight-loss rate, then how long until each reaches its spoil point. That estimate is blended with the **baseline** (average shelf life − days stored). Heat (C2) and humidity (C3) shorten it.
  * *Trained model*: once a few batches have been marked **spoiled**, run
    ```bash
    pip install scikit-learn joblib
    python manage.py train_model
    ```
    This compares linear regression with a random forest, testing each on batches it has never seen, and prints the MAE against the baseline. It saves the better model to `ml/`. After you restart the server, the dashboard uses it automatically.

## 6. Project structure

```
spoilage_predictor/
├── src/
│   ├── config/                 Django settings and root URLs
│   ├── accounts/               register, login, profile, user management
│   ├── monitor/
│   │   ├── models.py           Device, Batch, Reading, Alert
│   │   ├── services.py         classification, rules C1–C5, prediction, alerts, ingest
│   │   ├── views.py            pages + JSON API
│   │   ├── simulation.py       virtual storage box (realistic readings)
│   │   ├── management/commands/
│   │   │   ├── seed_demo.py        demo data
│   │   │   ├── simulate_device.py  fake ESP32 posting over HTTP
│   │   │   └── train_model.py      train + evaluate the days-left model
│   │   ├── templates/monitor/  HTML pages
│   │   └── static/monitor/     CSS, JS, Chart.js (bundled, works offline)
├── firmware/spoilage_box/  ESP32 Arduino code
└── scripts/
    ├── run.bat / run.sh        one-click start
    └── simulate.bat / simulate.sh   fake ESP32
```

## Email alerts

Every new alert is emailed to all **active admins who have an email address**, one personal email each
(severity, the problem, the recommended action, the latest readings and a button to open the batch).
The same problem is emailed at most once every 6 hours. Loading demo data never sends emails.

1. Copy `.env.example` to `.env` (next to `manage.py`) and fill in your SMTP settings.
   For Gmail, turn on 2-Step Verification and create an **App password**; use it as `EMAIL_HOST_PASSWORD`.
2. Restart the server.
3. As an admin, open **Device & API → Email alerts → Send test email**.

Without `EMAIL_HOST`, emails are printed in the server terminal instead of being sent.
`ALERT_EMAIL_MIN_LEVEL` (`info`, `warning`, `critical`) chooses which alerts are emailed.
`.env` is ignored by git, so the password is never committed.

## Settings

You can override these with environment variables: `DJANGO_SECRET_KEY`, `DJANGO_DEBUG` (0/1),
`DJANGO_ALLOWED_HOSTS`, `DEVICE_API_KEY`. If you change the API key, change it in the firmware too.
The demo values are for a local network only. Set a real secret key and `DJANGO_DEBUG=0` before putting the server online.
