"""Опциональный физический симулятор теплицы для локальных тестов без Wokwi.

Полностью повторяет MQTT-контракт прошивки `wokwi/main.py`:
- Birth / LWT в `availability`
- Приём команд из `desired`
- Отправка телеметрии в `reported` раз в 2 с с физикой тепла, влажности, почвы, бака и суточного света.

Запуск: `docker compose --profile sim up -d`
Внимание: при одновременной работе с реальным Wokwi ESP32 отключите симулятор (`docker compose stop simulator`).
"""

import json
import math
import random
import time

import paho.mqtt.client as mqtt

import config


class GreenhouseSimulator:
    def __init__(self):
        self.temp_c = 22.5
        self.humidity_pct = 62.0
        self.soil_pct = 50.0
        self.light_pct = 55.0
        self.tank_pct = 85.0

        self.desired = {
            "pump": False,
            "heater": False,
            "fan": False,
            "grow_light": False,
            "alarm": False,
        }
        self.pump_run_s = 0.0
        self.pump_cooldown_until = 0.0
        self.started_at = time.time()

        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"sim-greenhouse-{config.STUDENT_ID}-{int(time.time())}",
        )
        self.client.reconnect_delay_set(min_delay=1, max_delay=15)
        self.client.will_set(
            config.TOPIC_AVAIL,
            json.dumps({"status": "offline", "device_id": "sim-greenhouse"}),
            qos=1,
            retain=True,
        )
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if reason_code == 0:
            print(f"[SIM] Подключено к {config.MQTT_BROKER}:{config.MQTT_PORT}")
            client.publish(
                config.TOPIC_AVAIL,
                json.dumps({"status": "online", "device_id": "sim-greenhouse"}),
                qos=1,
                retain=True,
            )
            client.subscribe(config.TOPIC_DESIRED, qos=1)

    def _on_message(self, client, userdata, msg):
        if msg.topic != config.TOPIC_DESIRED:
            return
        try:
            data = json.loads(msg.payload.decode("utf-8", errors="replace"))
            for k in self.desired:
                if k in data:
                    self.desired[k] = bool(data[k])
        except Exception:
            pass

    def step(self, dt: float):
        now = time.time()
        local_failsafe = "NONE"

        req_pump = self.desired["pump"]
        req_heater = self.desired["heater"]
        req_fan = self.desired["fan"]
        req_light = self.desired["grow_light"]

        if req_pump and self.tank_pct < 10.0:
            req_pump = False
            local_failsafe = "DRY_RUN_BLOCK"
        if now < self.pump_cooldown_until:
            if req_pump:
                req_pump = False
                local_failsafe = "PUMP_COOLDOWN"
        elif req_pump:
            self.pump_run_s += dt
            if self.pump_run_s >= 30.0:
                req_pump = False
                self.pump_run_s = 0.0
                self.pump_cooldown_until = now + 20.0
                local_failsafe = "PUMP_MAX_TIME"
        else:
            self.pump_run_s = 0.0

        if req_heater and req_fan:
            req_heater = False
            local_failsafe = "INTERLOCK_HEAT_FAN"

        # Физика теплицы за шаг dt (секунды)
        ambient = 16.0
        d_temp = (ambient - self.temp_c) * 0.008
        if req_heater:
            d_temp += 0.35
        if req_fan:
            d_temp -= 0.40
        if req_light:
            d_temp += 0.04
        self.temp_c = max(5.0, min(42.0, self.temp_c + d_temp * dt + random.uniform(-0.04, 0.04)))

        d_hum = 0.08 if req_pump else -0.04
        if req_fan:
            d_hum -= 0.55
        elif req_heater:
            d_hum -= 0.15
        self.humidity_pct = max(25.0, min(95.0, self.humidity_pct + d_hum * dt + random.uniform(-0.1, 0.1)))

        if req_pump:
            self.soil_pct = min(100.0, self.soil_pct + 1.4 * dt)
            self.tank_pct = max(0.0, self.tank_pct - 0.35 * dt)
        else:
            self.soil_pct = max(0.0, self.soil_pct - 0.12 * dt)
            if self.tank_pct < 20.0 and random.random() < 0.03:
                # Имитация ручного долива бака
                self.tank_pct = 90.0

        # Естественный суточный цикл освещённости (ускоренный: 1 цикл = 3 мин)
        phase = ((now - self.started_at) % 180.0) / 180.0
        sun = max(10.0, 50.0 + 40.0 * math.sin(2.0 * math.pi * phase))
        self.light_pct = min(100.0, sun + (25.0 if req_light else 0.0))

        payload = {
            "device_id": "sim-greenhouse",
            "temp_c": round(self.temp_c, 2),
            "humidity_pct": round(self.humidity_pct, 2),
            "soil_moisture_pct": round(self.soil_pct, 1),
            "light_pct": round(self.light_pct, 1),
            "water_tank_pct": round(self.tank_pct, 1),
            "pump_actual": req_pump,
            "heater_actual": req_heater,
            "fan_actual": req_fan,
            "light_actual": req_light,
            "alarm_actual": self.desired["alarm"],
            "local_failsafe": local_failsafe,
            "uptime_s": int(now - self.started_at),
        }
        self.client.publish(config.TOPIC_REPORTED, json.dumps(payload), qos=0)

    def run(self):
        while True:
            try:
                self.client.connect(config.MQTT_BROKER, config.MQTT_PORT, keepalive=30)
                break
            except Exception as e:
                print(f"[SIM] Ошибка подключения: {e} -> повтор через 3 с")
                time.sleep(3)
        self.client.loop_start()
        try:
            while True:
                time.sleep(2.0)
                self.step(2.0)
        finally:
            self.client.loop_stop()
            self.client.disconnect()


if __name__ == "__main__":
    print("[SIM] Запуск виртуального симулятора теплицы...")
    GreenhouseSimulator().run()
