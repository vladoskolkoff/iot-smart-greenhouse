# Autonomous IoT Smart Greenhouse (`iot-smart-greenhouse`)

A full-stack, fault-tolerant **Smart Greenhouse / City-Farm IoT system** built around an **ESP32 (Wokwi MicroPython)** edge node, **MQTT (Birth / LWT / Device Twin)**, a **Python 3.13 Rule Engine & Agronomy Analytics backend**, **Open-Meteo weather adaptation**, **InfluxDB 2.10**, **Grafana**, **Node-RED 5.0 (FlowFuse Dashboard 2.0)**, and a **PIN-protected interactive Telegram Bot**.

## Architecture

```
+----------------------------------+        HTTPS (REST)        +------------------------+
|  Open-Meteo Weather API          | -------------------------> |                        |
|  (Temp, RH, Rain Prob, Solar)    |                            |   Python Controller    |
+----------------------------------+                            |   (controller.py)      |
                                                                |  - Pydantic v2         |
+----------------------------------+    MQTT (reported/avail)   |  - VPD & Dew Point     |
|  Wokwi ESP32 (MicroPython)       | -------------------------> |  - Mold Risk & SLA %   |
|  - DHT22 (Temp & Humidity)       |                            |  - Anomaly Detector    |
|  - Soil Moisture & Tank ADCs     | <------------------------- |  - Power Balancer      |
|  - Photoresistor (Light ADC)     |    MQTT (desired, QoS 1)   |  - PIN Anti-Bruteforce |
|  - Edge Failsafes & Watchdog     |                            +-----------+------------+
+----------------------------------+                                        |
                                                                            |
        +-------------------------------------------------------------------+
        |                               |                                   |
        v                               v                                   v
+---------------+           +-----------------------+           +-----------------------+
| InfluxDB 2.10 |           | Node-RED 5.0          |           | Telegram Bot (bot.py) |
| & Grafana     |           | FlowFuse Dashboard 2.0|           | - Inline Control UI   |
| (6 Panels)    |           | (Port 1881)           |           | - Push Alerts (HTML)  |
+---------------+           +-----------------------+           +-----------------------+
```

## Key Features

### 1. Edge Intelligence & Failsafes on ESP32 (`wokwi/main.py`)
- **Modern MicroPython APIs**: uses `adc.read_u16()`, `PWM.duty_u16()`, and standard `json` / `binascii` modules on the latest Wokwi ESP32 MicroPython runtime.
- **Non-blocking Wi-Fi & MQTT Auto-Reconnect**: `mqtt_try_connect()` runs asynchronously every `3 s` on disconnect, accompanied by active `client.ping()` keepalive every `15 s` and fresh client IDs per reconnect so local safety logic never freezes during network drops.
- **Dry-Run Pump Protection**: blocks water pump activation whenever `water_tank_pct < 10%` (`DRY_RUN_BLOCK`).
- **Pump Max Runtime Guard**: caps continuous irrigation at `30 s` followed by a mandatory `20 s` cooldown (`PUMP_MAX_TIME` / `PUMP_COOLDOWN`).
- **Hardware Interlock**: guarantees `heater` and `fan` relays are never energized simultaneously (`INTERLOCK_HEAT_FAN`).
- **Offline Safe Watchdog**: if MQTT connectivity is lost for `> 30 s`, switches into autonomous safe mode (`OFFLINE_SAFE`).
- **MQTT Birth & LWT**: publishes `{"status":"online"}` on connect and configures a retained `{"status":"offline"}` Last Will message (`QoS 1`).

### 2. Backend Rule Engine & Agronomy Physics (`backend/controller.py`)
- **Strict Data Contracts (Pydantic v2)**: validates all incoming sensor telemetry (`ReportedTelemetry`) and operator overrides (`OverrideCommand`), counting malformed packets.
- **Agronomy Calculations**: computes **VPD** (Vapor Pressure Deficit in kPa via Tetens formula), **Dew Point** (`°C` via Magnus formula), **Condensation / Mold Risk** (`T - Td < 2.0 °C`), and a rolling **SLA Health Score (%)**.
- **3 Crop Presets**: instant switching between **Tomato**, **Basil**, and **Strawberry** climate/soil/light hysteresis targets.
- **Weather-Aware Irrigation**: polls Open-Meteo REST API every 5 minutes and lowers soil moisture trigger thresholds when local hourly precipitation probability `>= 60%`.
- **Power Load Balancing (`<= 1.50 kW`)**: prioritizes loads (`climate -> pump -> grow_light`) so concurrent appliances never exceed the greenhouse electrical budget.
- **Anomaly & Stuck-Sensor Detection**: flags sudden non-physical spikes (`TEMP_SPIKE`, `SOIL_SPIKE`) and frozen sensor readings (`SENSOR_STUCK`).
- **PIN Security & Anti-Bruteforce**: verifies `OPERATOR_PIN` on every `override` command; 3 consecutive wrong PIN attempts trigger a `60 s` security lockout and an immediate Telegram alert.

### 3. Dashboards, Time-Series Storage & Telegram Operator Control
- **Node-RED 5.0 + FlowFuse Dashboard 2.0 (`nodered/`)**: live gauges (`Temperature`, `Humidity`, `VPD`, `SLA %`, `Soil Moisture`, `Water Tank`, `Light`, `Power kW`), LWT connection status, and PIN-authenticated operator controls (`AUTO / MANUAL`, crop selector, manual switches, `E-STOP`).
- **InfluxDB 2.10 + Grafana (`grafana/`)**: auto-provisioned Flux datasource and a 6-panel dashboard tracking air/outside/dew-point temperatures, moisture/tank levels, VPD & SLA, light & power, actuator timelines, and current summary stats.
- **Telegram Bot (`backend/bot.py`)**: HTML-formatted alerts (LWT offline/online, low tank, mold risk, critical temperature, sensor anomaly, PIN lockout) plus `/status` Inline Keyboard menu, `/auth <PIN>` 10-minute operator session, `/report`, and direct PIN commands (`/auto`, `/manual`, `/crop`, `/pump`, `/heater`, `/fan`, `/light`, `/estop`).

## Tech Stack

- **Edge / Hardware Simulation**: Wokwi ESP32 DevKit v4, MicroPython, `umqtt.simple`, DHT22, ADCs, PWM buzzer
- **Messaging**: MQTT v3.1.1 (`mqtt-dashboard.com` public HiveMQ broker, QoS 0/1, Retain, Birth/LWT)
- **Backend**: Python 3.13, `paho-mqtt` >= 2.2, `pydantic` >= 2.10, `influxdb-client` >= 1.49, `pyTelegramBotAPI` >= 4.30, `requests`
- **Time-Series & Visualization**: InfluxDB 2.10, Grafana OSS, Node-RED 5.0.10 + `@flowfuse/node-red-dashboard`
- **Orchestration**: Docker & Docker Compose

## Repository Structure

```text
.
├── .env.example                 # Environment variable template (copy to .env)
├── .gitignore
├── docker-compose.yml           # InfluxDB 2.10, Grafana, Node-RED, Controller, Bot, optional Simulator
├── wokwi/
│   ├── diagram.json             # Wokwi ESP32 wiring schematic (DHT22, 2x pots, LDR, 4x LEDs, buzzer)
│   ├── main.py                  # MicroPython firmware with Edge failsafes & non-blocking reconnect
│   └── wokwi.toml               # Wokwi simulator config
├── backend/
│   ├── Dockerfile               # Python 3.13-slim image
│   ├── requirements.txt
│   ├── config.py                # Env settings, MQTT topics, power budget, crop presets
│   ├── controller.py            # Rule Engine, VPD/SLA physics, Open-Meteo, InfluxDB & alerts
│   ├── bot.py                   # Interactive Telegram Bot with Inline UI & PIN auth
│   └── simulator.py             # Optional physics simulator (--profile sim) for testing without Wokwi
├── nodered/
│   ├── Dockerfile               # Node-RED 5.0.10 + FlowFuse Dashboard 2.0
│   └── data/
│       ├── settings.js
│       └── flows.json           # Pre-built Dashboard 2.0 & MQTT override flow
└── grafana/
    ├── provisioning/
    │   ├── datasources/influxdb.yml
    │   └── dashboards/dashboards.yml
    └── dashboards/greenhouse_dashboard.json
```

## MQTT Topic Contract

Base prefix: `fefu/<student_id>/greenhouse` (default `fefu/oskolkov/greenhouse`).

| Topic | Direction | QoS / Retain | Purpose |
| :--- | :--- | :--- | :--- |
| `.../availability` | ESP32 -> Broker | `QoS 1`, `Retain: true` | Birth (`{"status":"online"}`) and LWT (`{"status":"offline"}`) |
| `.../reported` | ESP32 -> Controller | `QoS 0`, `Retain: false` | Sensor telemetry, actual relay states, local failsafe flag |
| `.../desired` | Controller -> ESP32 | `QoS 1`, `Retain: true` | Target actuator states (`pump`, `heater`, `fan`, `grow_light`, `alarm`) |
| `.../override` | Bot / Node-RED -> Controller | `QoS 1`, `Retain: false` | PIN-authenticated operator commands (`SET_MODE`, `SET_CROP`, `SET_ACTUATOR`, `ESTOP`) |
| `.../state` | Controller -> UIs / Bot | `QoS 0`, `Retain: true` | Enriched Digital Twin JSON (telemetry + VPD/SLA + weather + alerts) |

## Quick Start

### 1. Configure Environment
```bash
cp .env.example .env
```
Edit `.env` and fill in your `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `OPERATOR_PIN`, and InfluxDB credentials.

### 2. Start Backend & Visualization Stack
```bash
docker compose up -d --build
```

### 3. Run Edge Firmware on Wokwi
1. Open [wokwi.com](https://wokwi.com) and create a new **ESP32 (MicroPython)** project.
2. Copy the contents of `wokwi/diagram.json` and `wokwi/main.py` into the project tabs.
3. Click **Start Simulation**.

*(Optional)* To test locally without Wokwi using the built-in physics simulator:
```bash
docker compose --profile sim up -d --build
```
Stop `simulator` (`docker compose stop simulator`) before connecting a live Wokwi ESP32 instance.

### 4. Access Interfaces
- **Node-RED Dashboard 2.0**: `http://localhost:1881/dashboard` (Flow Editor: `http://localhost:1881`)
- **Grafana**: `http://localhost:3000` (default credentials `admin` / `admin`, dashboard in *IoT Final*)
- **InfluxDB UI**: `http://localhost:8086`
- **Telegram Bot**: send `/start`, `/status`, and `/auth <PIN>`
