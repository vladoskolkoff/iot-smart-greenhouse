"""Управляющий IoT-движок умной теплицы (Smart Greenhouse Controller).

Функции:
- Валидация входящей телеметрии (Pydantic v2) и защита от сбоев датчиков.
- Отслеживание присутствия устройства через Birth/LWT (availability) + таймаут 20 с.
- Погодная адаптация через Open-Meteo REST API (Владивосток, текущий час).
- Агрономическая физика: VPD (кПа), точка росы (°C), риск плесени/конденсата, SLA %.
- Детектор аномалий и «залипших» датчиков.
- Rule Engine с гистерезисом, защитой сухого хода, приоритетным Load Balancing (<= 1.5 кВт).
- Проверка PIN-кода на командах override + Anti-Bruteforce блокировка (3 ошибки -> 60 с).
- Пакетная запись в InfluxDB 2.7 и неблокирующие push-уведомления в Telegram (HTML, без эмодзи).
"""

from collections import deque
from datetime import datetime
import html
import json
import math
import threading
import time
from typing import Literal, Optional

from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import WriteOptions
import paho.mqtt.client as mqtt
from pydantic import BaseModel, Field, ValidationError
import requests

import config


class ReportedTelemetry(BaseModel):
    device_id: str = "esp32-greenhouse"
    temp_c: float = Field(ge=-40.0, le=80.0)
    humidity_pct: float = Field(ge=0.0, le=100.0)
    soil_moisture_pct: float = Field(ge=0.0, le=100.0)
    light_pct: float = Field(ge=0.0, le=100.0)
    water_tank_pct: float = Field(ge=0.0, le=100.0)
    pump_actual: bool = False
    heater_actual: bool = False
    fan_actual: bool = False
    light_actual: bool = False
    alarm_actual: bool = False
    local_failsafe: str = "NONE"
    uptime_s: Optional[int] = None


class OverrideCommand(BaseModel):
    pin: str
    action: Literal[
        "SET_MODE",
        "SET_CROP",
        "SET_ACTUATOR",
        "SET_ACTUATORS",
        "ESTOP",
        "RESET_STATS",
    ]
    mode: Optional[Literal["AUTO", "MANUAL", "ESTOP"]] = None
    crop: Optional[Literal["tomato", "basil", "strawberry"]] = None
    actuator: Optional[Literal["pump", "heater", "fan", "grow_light"]] = None
    value: Optional[bool] = None
    pump: Optional[bool] = None
    heater: Optional[bool] = None
    fan: Optional[bool] = None
    grow_light: Optional[bool] = None
    source: str = "operator"


def calc_vpd_and_dewpoint(temp_c: float, rh_pct: float) -> tuple[float, float]:
    """Расчёт VPD (кПа) и точки росы (°C) по формуле Тетенса / Магнуса."""
    es = 0.6108 * math.exp((17.27 * temp_c) / (temp_c + 237.3))
    ea = es * (max(1.0, min(100.0, rh_pct)) / 100.0)
    vpd = max(0.0, es - ea)

    gamma = math.log(max(1.0, min(100.0, rh_pct)) / 100.0) + (17.27 * temp_c) / (temp_c + 237.3)
    dew_point = (237.3 * gamma) / (17.27 - gamma)
    return round(vpd, 3), round(dew_point, 2)


class GreenhouseController:
    def __init__(self):
        self.lock = threading.RLock()
        self.mode = "AUTO"
        self.crop = "tomato"

        self.online = False
        self.last_seen_ts = 0.0
        self.last_reported: Optional[ReportedTelemetry] = None

        self.desired = {
            "pump": False,
            "heater": False,
            "fan": False,
            "grow_light": False,
            "alarm": False,
        }
        self.manual_targets = {
            "pump": False,
            "heater": False,
            "fan": False,
            "grow_light": False,
        }

        self.weather = {
            "temp_c": None,
            "humidity_pct": None,
            "precip_prob_pct": 0.0,
            "rain_mm": 0.0,
            "radiation_wm2": 0.0,
            "updated_at": 0.0,
        }

        # Статистика и защита
        self.bad_packets = 0
        self.wrong_pin_count = 0
        self.lockout_until = 0.0
        self.sla_window: deque[int] = deque(maxlen=180)
        self.prev_temp: Optional[float] = None
        self.prev_soil: Optional[float] = None
        self.stuck_ticks = 0
        self.anomaly_flag = "OK"
        self.alert_cooldowns: dict[str, float] = {}
        self.active_alerts: list[str] = []

        # Энергоучёт (кВт·ч) и счётчики поливов
        self.energy_kwh = 0.0
        self.last_energy_ts = time.time()
        self.irrigation_count = 0
        self.prev_pump_actual = False

        # InfluxDB
        self.influx_client = None
        self.write_api = None
        self._init_influx()

        # MQTT с быстрым автопереподключением
        self.mqtt_client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"gh-controller-{config.STUDENT_ID}-{int(time.time())}",
        )
        self.mqtt_client.reconnect_delay_set(min_delay=1, max_delay=15)
        self.mqtt_client.on_connect = self._on_connect
        self.mqtt_client.on_disconnect = self._on_disconnect
        self.mqtt_client.on_message = self._on_message

    def _init_influx(self):
        if not config.INFLUX_TOKEN:
            print("[INFLUX] Токен не задан, запись в InfluxDB отключена.")
            return
        try:
            self.influx_client = InfluxDBClient(
                url=config.INFLUX_URL,
                token=config.INFLUX_TOKEN,
                org=config.INFLUX_ORG,
            )
            self.write_api = self.influx_client.write_api(
                write_options=WriteOptions(batch_size=10, flush_interval=2000)
            )
            print(f"[INFLUX] Подключено к {config.INFLUX_URL} (bucket={config.INFLUX_BUCKET})")
        except Exception as e:
            print(f"[INFLUX] Ошибка инициализации: {e}")

    def send_telegram_alert(self, key: str, text_html: str, cooldown_s: int = 120):
        if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
            return
        now = time.time()
        if (now - self.alert_cooldowns.get(key, 0.0)) < cooldown_s:
            return
        self.alert_cooldowns[key] = now

        def _post():
            try:
                url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
                r = requests.post(
                    url,
                    json={"chat_id": config.TELEGRAM_CHAT_ID, "text": text_html, "parse_mode": "HTML"},
                    timeout=6,
                )
                if r.ok:
                    print(f"[TG ALERT] {key}: отправлено")
                else:
                    print(f"[TG ALERT] {key}: HTTP {r.status_code} {r.text}")
            except Exception as e:
                print(f"[TG ALERT] Ошибка отправки: {e}")

        threading.Thread(target=_post, daemon=True).start()

    def write_event(self, event_type: str, message: str, value: float = 1.0):
        if not self.write_api:
            return
        try:
            pt = (
                Point("greenhouse_events")
                .tag("student_id", config.STUDENT_ID)
                .tag("event_type", event_type)
                .field("value", float(value))
                .field("message", message)
                .time(time.time_ns(), WritePrecision.NS)
            )
            self.write_api.write(bucket=config.INFLUX_BUCKET, org=config.INFLUX_ORG, record=pt)
        except Exception as e:
            print(f"[INFLUX EVENT] Ошибка записи: {e}")

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if reason_code == 0:
            print(f"[MQTT] Подключено к {config.MQTT_BROKER}:{config.MQTT_PORT}")
            client.subscribe(config.TOPIC_AVAIL, qos=1)
            client.subscribe(config.TOPIC_REPORTED, qos=0)
            client.subscribe(config.TOPIC_OVERRIDE, qos=1)
        else:
            print(f"[MQTT] Ошибка подключения: {reason_code}")

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties=None):
        if reason_code != 0:
            print(f"[MQTT] Разрыв соединения (code={reason_code}), автопереподключение...")

    def _on_message(self, client, userdata, msg):
        topic = msg.topic
        payload_raw = msg.payload.decode("utf-8", errors="replace").strip()

        if topic == config.TOPIC_AVAIL:
            self._handle_availability(payload_raw)
        elif topic == config.TOPIC_REPORTED:
            self._handle_reported(payload_raw)
        elif topic == config.TOPIC_OVERRIDE:
            self._handle_override(payload_raw)

    def _handle_availability(self, raw: str):
        status = "offline"
        try:
            data = json.loads(raw)
            status = str(data.get("status", "offline")).lower()
        except Exception:
            if "online" in raw.lower():
                status = "online"

        with self.lock:
            now = time.time()
            # Игнорируем устаревшее retained offline, если только что приходила свежая телеметрия
            if status == "offline" and self.last_seen_ts > 0 and (now - self.last_seen_ts) < 5.0:
                return

            was_online = self.online
            self.online = (status == "online")
            if self.online:
                self.last_seen_ts = now
            if was_online != self.online:
                evt = "ONLINE" if self.online else "OFFLINE_LWT"
                print(f"[AVAILABILITY] Теплица -> {status.upper()}")
                self.write_event(evt, f"Статус ESP32: {status.upper()}")
                sid = html.escape(config.STUDENT_ID)
                if not self.online:
                    self.send_telegram_alert(
                        "lwt_offline",
                        f"<b>[СВЯЗЬ] Потеряна связь с теплицей (<code>{sid}</code>)</b>\n"
                        f"Сработал механизм LWT (<code>offline</code>). Проверьте питание ESP32 / Wokwi.",
                        cooldown_s=30,
                    )
                else:
                    self.send_telegram_alert(
                        "lwt_online",
                        f"<b>[СВЯЗЬ] Теплица (<code>{sid}</code>) снова в сети</b>\n"
                        f"Получено Birth-сообщение (<code>online</code>).",
                        cooldown_s=15,
                    )
                self._publish_state()

    def _handle_override(self, raw: str):
        now = time.time()
        with self.lock:
            if now < self.lockout_until:
                left = int(self.lockout_until - now)
                print(f"[SECURITY] Команда отклонена: активна блокировка ({left} с)")
                return

            try:
                cmd = OverrideCommand.model_validate_json(raw)
            except ValidationError as e:
                self.bad_packets += 1
                print(f"[OVERRIDE] Невалидная команда: {e}")
                return

            if cmd.pin != config.OPERATOR_PIN:
                self.wrong_pin_count += 1
                print(f"[SECURITY] Неверный ПИН ({self.wrong_pin_count}/3) от {cmd.source}")
                self.write_event("BAD_PIN", f"Неверный PIN ({cmd.source})", float(self.wrong_pin_count))
                if self.wrong_pin_count >= 3:
                    self.lockout_until = now + 60.0
                    self.wrong_pin_count = 0
                    src = html.escape(cmd.source)
                    self.send_telegram_alert(
                        "pin_lockout",
                        f"<b>[БЕЗОПАСНОСТЬ] Блокировка команд на 60 с</b>\n"
                        f"Зафиксировано 3 попытки ввода неверного PIN-кода (источник: <code>{src}</code>).",
                        cooldown_s=10,
                    )
                return

            # Верный PIN — сбрасываем счётчик ошибок
            self.wrong_pin_count = 0

            if cmd.action == "ESTOP":
                self.mode = "ESTOP"
                for k in self.manual_targets:
                    self.manual_targets[k] = False
                self.write_event("ESTOP", f"Аварийная остановка ({cmd.source})")
                src = html.escape(cmd.source)
                self.send_telegram_alert(
                    "estop",
                    f"<b>[E-STOP] Активирована аварийная остановка</b> (источник: <code>{src}</code>). Все нагрузки отключены.",
                    cooldown_s=5,
                )
            elif cmd.action == "SET_MODE" and cmd.mode:
                self.mode = cmd.mode
                if cmd.mode == "MANUAL" and self.last_reported:
                    self.manual_targets = {
                        "pump": self.last_reported.pump_actual,
                        "heater": self.last_reported.heater_actual,
                        "fan": self.last_reported.fan_actual,
                        "grow_light": self.last_reported.light_actual,
                    }
                self.write_event("MODE_CHANGE", f"Режим -> {self.mode} ({cmd.source})")
            elif cmd.action == "SET_CROP" and cmd.crop:
                self.crop = cmd.crop
                self.write_event("CROP_CHANGE", f"Культура -> {self.crop} ({cmd.source})")
            elif cmd.action == "SET_ACTUATOR" and cmd.actuator and cmd.value is not None:
                self.mode = "MANUAL"
                self.manual_targets[cmd.actuator] = bool(cmd.value)
                if cmd.actuator == "heater" and cmd.value:
                    self.manual_targets["fan"] = False
                elif cmd.actuator == "fan" and cmd.value:
                    self.manual_targets["heater"] = False
            elif cmd.action == "SET_ACTUATORS":
                self.mode = "MANUAL"
                for k in ("pump", "heater", "fan", "grow_light"):
                    val = getattr(cmd, k)
                    if val is not None:
                        self.manual_targets[k] = bool(val)
                if self.manual_targets["heater"] and self.manual_targets["fan"]:
                    self.manual_targets["heater"] = False
            elif cmd.action == "RESET_STATS":
                self.sla_window.clear()
                self.energy_kwh = 0.0
                self.irrigation_count = 0
                self.bad_packets = 0

            self._evaluate_and_publish()

    def _handle_reported(self, raw: str):
        try:
            tel = ReportedTelemetry.model_validate_json(raw)
        except ValidationError as e:
            with self.lock:
                self.bad_packets += 1
            print(f"[TELEMETRY] Отклонена невалидная телеметрия: {e}")
            return

        with self.lock:
            now = time.time()
            was_online = self.online
            self.online = True
            self.last_seen_ts = now
            if not was_online:
                print("[AVAILABILITY] Теплица -> ONLINE (восстановление по телеметрии)")
                self.write_event("ONLINE", "Статус ESP32: ONLINE (по телеметрии)")

            # Счётчик поливов
            if tel.pump_actual and not self.prev_pump_actual:
                self.irrigation_count += 1
            self.prev_pump_actual = tel.pump_actual

            # Энергопотребление и накопление кВт·ч (шаг ограничен 30 с от раздувания при офлайне)
            dt_s = min(30.0, max(0.0, now - self.last_energy_ts))
            self.last_energy_ts = now
            actual_kw = self._calc_power_kw(
                tel.pump_actual, tel.heater_actual, tel.fan_actual, tel.light_actual
            )
            self.energy_kwh = round(self.energy_kwh + actual_kw * (dt_s / 3600.0), 4)

            # Детектор аномалий и залипания датчика (пороги адаптированы под Wokwi-слайдеры)
            anomaly = "OK"
            if self.prev_temp is not None and abs(tel.temp_c - self.prev_temp) > 20.0:
                anomaly = "TEMP_SPIKE"
            elif self.prev_soil is not None and abs(tel.soil_moisture_pct - self.prev_soil) > 60.0:
                anomaly = "SOIL_SPIKE"
            elif (
                self.prev_temp is not None
                and self.prev_soil is not None
                and tel.temp_c == self.prev_temp
                and tel.soil_moisture_pct == self.prev_soil
                and (tel.heater_actual or tel.pump_actual)
            ):
                self.stuck_ticks += 1
                if self.stuck_ticks >= 60:
                    anomaly = "SENSOR_STUCK"
            else:
                self.stuck_ticks = 0

            self.prev_temp = tel.temp_c
            self.prev_soil = tel.soil_moisture_pct
            self.anomaly_flag = anomaly
            if anomaly != "OK":
                self.write_event("ANOMALY", f"Аномалия телеметрии: {anomaly}")
                self.send_telegram_alert(
                    f"anomaly_{anomaly}",
                    f"<b>[АНОМАЛИЯ] Зафиксировано отклонение датчика (<code>{html.escape(anomaly)}</code>)</b>\n"
                    f"T={tel.temp_c:.1f} °C, Почва={tel.soil_moisture_pct:.1f}%",
                    cooldown_s=180,
                )

            self.last_reported = tel
            self._evaluate_and_publish(write_influx=True)

    @staticmethod
    def _calc_power_kw(pump: bool, heater: bool, fan: bool, light: bool) -> float:
        kw = config.POWER_BASE_KW
        if pump:
            kw += config.POWER_RATINGS_KW["pump"]
        if heater:
            kw += config.POWER_RATINGS_KW["heater"]
        if fan:
            kw += config.POWER_RATINGS_KW["fan"]
        if light:
            kw += config.POWER_RATINGS_KW["grow_light"]
        return round(kw, 2)

    def _evaluate_and_publish(self, write_influx: bool = False):
        if not self.last_reported:
            self._publish_state()
            return

        tel = self.last_reported
        preset = config.CROP_PRESETS[self.crop]
        vpd_kpa, dew_point_c = calc_vpd_and_dewpoint(tel.temp_c, tel.humidity_pct)
        mold_risk = (tel.temp_c - dew_point_c) < 2.0 or tel.humidity_pct > (preset["hum_high"] + 10.0)

        # Погодная коррекция полива при высокой вероятности дождя / сырой погоды
        precip_prob = float(self.weather.get("precip_prob_pct") or 0.0)
        soil_low = preset["soil_low"] - (4.0 if precip_prob >= 60.0 else 0.0)
        soil_high = preset["soil_high"]

        # Оценка SLA (1 = параметры в норме)
        sla_ok = (
            (preset["temp_low"] - 1.5) <= tel.temp_c <= (preset["temp_high"] + 2.0)
            and tel.soil_moisture_pct >= (soil_low - 5.0)
            and self.anomaly_flag not in ("TEMP_SPIKE", "SOIL_SPIKE")
        )
        self.sla_window.append(1 if sla_ok else 0)
        sla_pct = round(100.0 * sum(self.sla_window) / len(self.sla_window), 1)

        alerts: list[str] = []
        if tel.water_tank_pct < 15.0:
            alerts.append(f"Низкий бак воды ({tel.water_tank_pct:.0f}%)")
            self.send_telegram_alert(
                "low_tank",
                f"<b>[БАК] Мало воды в баке:</b> <code>{tel.water_tank_pct:.1f}%</code>. Полив заблокирован до долива.",
                cooldown_s=180,
            )
        if mold_risk:
            alerts.append("Риск конденсата/плесени")
            self.send_telegram_alert(
                "mold_risk",
                f"<b>[РИСК ПЛЕСЕНИ] Возможен конденсат</b>\n"
                f"T={tel.temp_c:.1f} °C, Точка росы={dew_point_c:.1f} °C, Влажность={tel.humidity_pct:.0f}%.",
                cooldown_s=240,
            )
        if tel.temp_c < (preset["temp_low"] - 3.0) or tel.temp_c > (preset["temp_high"] + 4.0):
            alerts.append(f"Критическая температура ({tel.temp_c:.1f} °C)")
            self.send_telegram_alert(
                "temp_crit",
                f"<b>[ТЕМПЕРАТУРА] Выход за критический порог:</b> <code>{tel.temp_c:.1f} °C</code> (цель {preset['temp_low']}-{preset['temp_high']} °C).",
                cooldown_s=180,
            )
        if tel.local_failsafe not in ("NONE", ""):
            alerts.append(f"Edge-защита: {tel.local_failsafe}")

        self.active_alerts = alerts

        # Расчёт желаемых состояний актуаторов
        want = {"pump": False, "heater": False, "fan": False, "grow_light": False, "alarm": False}

        if self.mode == "ESTOP":
            want["alarm"] = len(alerts) > 0
        elif self.mode == "MANUAL":
            want["pump"] = self.manual_targets["pump"] and tel.water_tank_pct >= 15.0
            want["heater"] = self.manual_targets["heater"]
            want["fan"] = self.manual_targets["fan"]
            want["grow_light"] = self.manual_targets["grow_light"]
            if want["heater"] and want["fan"]:
                want["heater"] = False
            want["alarm"] = tel.water_tank_pct < 10.0
        else:
            # AUTO Rule Engine с гистерезисом
            temp_mid = (preset["temp_low"] + preset["temp_high"]) / 2.0
            prev_h = self.desired["heater"]
            prev_f = self.desired["fan"]
            prev_p = self.desired["pump"]
            prev_l = self.desired["grow_light"]

            want_heater = (tel.temp_c < (temp_mid if prev_h else preset["temp_low"]))
            want_fan = (
                tel.temp_c > (preset["temp_high"] - 1.5 if prev_f else preset["temp_high"])
                or mold_risk
            )
            if want_fan:
                want_heater = False

            want_pump = (
                tel.water_tank_pct >= 15.0
                and tel.soil_moisture_pct < (soil_high if prev_p else soil_low)
            )
            want_light = tel.light_pct < (preset["light_high"] if prev_l else preset["light_low"])

            want["heater"] = want_heater
            want["fan"] = want_fan
            want["pump"] = want_pump
            want["grow_light"] = want_light
            want["alarm"] = tel.water_tank_pct < 10.0 or tel.temp_c > (preset["temp_high"] + 5.0)

        # Балансировка мощности (<= POWER_LIMIT_KW = 1.50 кВт)
        # Приоритет: климат (heater/fan) -> полив (pump) -> досветка (grow_light)
        budget = config.POWER_LIMIT_KW - config.POWER_BASE_KW
        for name in ("heater", "fan", "pump", "grow_light"):
            if want[name]:
                cost = config.POWER_RATINGS_KW[name]
                if cost <= round(budget + 1e-6, 4):
                    budget -= cost
                else:
                    want[name] = False

        # Публикация desired при изменении или периодически
        desired_changed = (want != self.desired)
        self.desired = want
        if desired_changed or write_influx:
            self.mqtt_client.publish(
                config.TOPIC_DESIRED,
                json.dumps(self.desired),
                qos=1,
                retain=True,
            )

        # Запись в InfluxDB
        if write_influx and self.write_api:
            self._write_telemetry_influx(tel, vpd_kpa, dew_point_c, sla_pct)

        # Публикация расширенного Digital Twin в TOPIC_STATE
        self._publish_state(vpd_kpa=vpd_kpa, dew_point_c=dew_point_c, sla_pct=sla_pct)

    def _write_telemetry_influx(
        self,
        tel: ReportedTelemetry,
        vpd_kpa: float,
        dew_point_c: float,
        sla_pct: float,
    ):
        try:
            actual_kw = self._calc_power_kw(
                tel.pump_actual, tel.heater_actual, tel.fan_actual, tel.light_actual
            )
            ts = time.time_ns()
            p_tel = (
                Point("greenhouse_telemetry")
                .tag("student_id", config.STUDENT_ID)
                .tag("device_id", tel.device_id)
                .tag("crop", self.crop)
                .field("temp_c", float(tel.temp_c))
                .field("humidity_pct", float(tel.humidity_pct))
                .field("soil_moisture_pct", float(tel.soil_moisture_pct))
                .field("light_pct", float(tel.light_pct))
                .field("water_tank_pct", float(tel.water_tank_pct))
                .field("vpd_kpa", float(vpd_kpa))
                .field("dew_point_c", float(dew_point_c))
                .field("sla_pct", float(sla_pct))
                .field("power_kw", float(actual_kw))
                .field("energy_kwh", float(self.energy_kwh))
                .time(ts, WritePrecision.NS)
            )
            p_act = (
                Point("greenhouse_actuators")
                .tag("student_id", config.STUDENT_ID)
                .tag("mode", self.mode)
                .field("pump", 1 if tel.pump_actual else 0)
                .field("heater", 1 if tel.heater_actual else 0)
                .field("fan", 1 if tel.fan_actual else 0)
                .field("grow_light", 1 if tel.light_actual else 0)
                .field("alarm", 1 if tel.alarm_actual else 0)
                .field("online", 1 if self.online else 0)
                .time(ts, WritePrecision.NS)
            )
            self.write_api.write(bucket=config.INFLUX_BUCKET, org=config.INFLUX_ORG, record=[p_tel, p_act])
        except Exception as e:
            print(f"[INFLUX] Ошибка записи телеметрии: {e}")

    def _publish_state(
        self,
        vpd_kpa: Optional[float] = None,
        dew_point_c: Optional[float] = None,
        sla_pct: Optional[float] = None,
    ):
        tel = self.last_reported
        preset = config.CROP_PRESETS[self.crop]
        if tel and (vpd_kpa is None or dew_point_c is None):
            vpd_kpa, dew_point_c = calc_vpd_and_dewpoint(tel.temp_c, tel.humidity_pct)
        if sla_pct is None:
            sla_pct = (
                round(100.0 * sum(self.sla_window) / len(self.sla_window), 1)
                if self.sla_window
                else 100.0
            )

        actual_kw = (
            self._calc_power_kw(
                tel.pump_actual, tel.heater_actual, tel.fan_actual, tel.light_actual
            )
            if tel
            else 0.0
        )

        state_payload = {
            "student_id": config.STUDENT_ID,
            "online": self.online,
            "mode": self.mode,
            "crop": self.crop,
            "crop_name_ru": preset["name_ru"],
            "preset": preset,
            "telemetry": tel.model_dump() if tel else None,
            "desired": self.desired,
            "agronomy": {
                "vpd_kpa": vpd_kpa,
                "dew_point_c": dew_point_c,
                "sla_pct": sla_pct,
                "power_kw": actual_kw,
                "power_limit_kw": config.POWER_LIMIT_KW,
                "energy_kwh": self.energy_kwh,
                "irrigation_count": self.irrigation_count,
                "anomaly": self.anomaly_flag,
            },
            "weather": self.weather,
            "alerts": self.active_alerts,
            "security": {
                "bad_packets": self.bad_packets,
                "lockout_sec_left": max(0, int(self.lockout_until - time.time())),
            },
            "updated_ts": int(time.time()),
        }
        self.mqtt_client.publish(
            config.TOPIC_STATE,
            json.dumps(state_payload, ensure_ascii=False),
            qos=0,
            retain=True,
        )

    def weather_loop(self):
        url = (
            f"https://api.open-meteo.com/v1/forecast"
            f"?latitude={config.WEATHER_LAT}&longitude={config.WEATHER_LON}"
            f"&current=temperature_2m,relative_humidity_2m,rain,shortwave_radiation"
            f"&hourly=precipitation_probability&forecast_days=1&timezone=Asia%2FVladivostok"
        )
        while True:
            try:
                r = requests.get(url, timeout=10)
                r.raise_for_status()
                data = r.json()
                cur = data.get("current", {})
                probs = data.get("hourly", {}).get("precipitation_probability") or [0]
                hour_idx = min(max(0, datetime.now().hour), len(probs) - 1)
                hourly_prob = probs[hour_idx] or 0
                with self.lock:
                    self.weather = {
                        "temp_c": cur.get("temperature_2m"),
                        "humidity_pct": cur.get("relative_humidity_2m"),
                        "rain_mm": cur.get("rain", 0.0),
                        "radiation_wm2": cur.get("shortwave_radiation", 0.0),
                        "precip_prob_pct": hourly_prob,
                        "updated_at": int(time.time()),
                    }
                    if self.write_api and cur.get("temperature_2m") is not None:
                        pt = (
                            Point("greenhouse_weather")
                            .tag("student_id", config.STUDENT_ID)
                            .field("outside_temp_c", float(cur["temperature_2m"]))
                            .field("outside_hum_pct", float(cur.get("relative_humidity_2m", 0)))
                            .field("precip_prob_pct", float(hourly_prob))
                            .time(time.time_ns(), WritePrecision.NS)
                        )
                        self.write_api.write(bucket=config.INFLUX_BUCKET, org=config.INFLUX_ORG, record=pt)
                    self._publish_state()
                print(f"[WEATHER] Open-Meteo: {self.weather['temp_c']} °C, осадки={hourly_prob}%")
            except Exception as e:
                print(f"[WEATHER] Ошибка запроса Open-Meteo: {e}")
            time.sleep(300)

    def watchdog_loop(self):
        while True:
            time.sleep(5)
            with self.lock:
                if self.online and self.last_seen_ts > 0 and (time.time() - self.last_seen_ts) > 20.0:
                    self.online = False
                    print("[WATCHDOG] Таймаут телеметрии > 20 с -> OFFLINE")
                    self.write_event("TIMEOUT_OFFLINE", "Таймаут телеметрии > 20 с")
                    sid = html.escape(config.STUDENT_ID)
                    self.send_telegram_alert(
                        "timeout_offline",
                        f"<b>[ТАЙМАУТ] Нет данных от теплицы (<code>{sid}</code>)</b>\n"
                        f"Телеметрия не поступает более 20 с.",
                        cooldown_s=60,
                    )
                    self._publish_state()

    def run(self):
        threading.Thread(target=self.weather_loop, daemon=True).start()
        threading.Thread(target=self.watchdog_loop, daemon=True).start()
        while True:
            try:
                self.mqtt_client.connect(config.MQTT_BROKER, config.MQTT_PORT, keepalive=30)
                self.mqtt_client.loop_forever()
            except Exception as e:
                print(f"[MQTT] Ошибка соединения: {e} -> повтор через 5 с")
                time.sleep(5)


if __name__ == "__main__":
    print(f"[CONTROLLER] Запуск контроллера теплицы для student_id={config.STUDENT_ID}...")
    GreenhouseController().run()
