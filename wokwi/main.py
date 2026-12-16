"""Прошивка ESP32 (MicroPython) для умной теплицы (Smart Greenhouse — oskolkov).

Датчики:
- DHT22 (GPIO 15): температура и влажность воздуха
- Потенциометр 1 (GPIO 34, ADC1): влажность почвы (0..100%)
- Фоторезистор (GPIO 35, ADC1): освещённость (0..100%)
- Потенциометр 2 (GPIO 32, ADC1): уровень воды в баке (0..100%)

Актуаторы:
- Помпа (GPIO 26, синий LED)
- Обогреватель (GPIO 27, красный LED)
- Вентилятор (GPIO 14, зелёный LED)
- Фитолампа (GPIO 13, жёлтый LED)
- Аварийный зуммер (GPIO 25)

Встроенная Edge-защита (работает локально на ESP32 без сервера):
1. Защита от сухого хода помпы (уровень воды < 10%).
2. Ограничение непрерывного полива (макс. 30 с + охлаждение 20 с).
3. Аппаратное взаимное исключение обогревателя и вентилятора.
4. Неблокирующее автопереподключение Wi-Fi / MQTT + Watchdog при потере связи > 30 с.
"""

import network
import time
import machine
import ubinascii
import ujson
from machine import Pin, ADC, PWM
import dht
from umqtt.simple import MQTTClient

SSID = "Wokwi-GUEST"
PASSWORD = ""

MQTT_BROKER = "mqtt-dashboard.com"
MQTT_PORT = 1883
PREFIX = "fefu/oskolkov/greenhouse"

TOPIC_AVAIL = (PREFIX + "/availability").encode()
TOPIC_REPORTED = (PREFIX + "/reported").encode()
TOPIC_DESIRED = (PREFIX + "/desired").encode()

MEASURE_S = 2
HEARTBEAT_S = 5
PING_INTERVAL_S = 15
RECONNECT_RETRY_S = 3
PUMP_MAX_RUN_S = 30
PUMP_COOLDOWN_S = 20
OFFLINE_WATCHDOG_S = 30

FAILSAFE_RU = {
    "NONE": "норма",
    "DRY_RUN_BLOCK": "блокировка сухого хода помпы (бак < 10%)",
    "PUMP_COOLDOWN": "пауза охлаждения помпы",
    "PUMP_MAX_TIME": "превышено макс. время полива (30 с)",
    "INTERLOCK_HEAT_FAN": "взаимоблокировка обогрева и вентилятора",
    "OFFLINE_SAFE": "автономный безопасный режим (нет связи > 30 с)",
}

# Датчики
dht_sensor = dht.DHT22(Pin(15))

adc_soil = ADC(Pin(34))
adc_soil.atten(ADC.ATTN_11DB)

adc_light = ADC(Pin(35))
adc_light.atten(ADC.ATTN_11DB)

adc_tank = ADC(Pin(32))
adc_tank.atten(ADC.ATTN_11DB)

# Актуаторы
pin_pump = Pin(26, Pin.OUT)
pin_heater = Pin(27, Pin.OUT)
pin_fan = Pin(14, Pin.OUT)
pin_light = Pin(13, Pin.OUT)
buzzer_pwm = PWM(Pin(25))
buzzer_pwm.duty(0)

desired = {
    "pump": False,
    "heater": False,
    "fan": False,
    "grow_light": False,
    "alarm": False,
}
actual = {
    "pump": False,
    "heater": False,
    "fan": False,
    "grow_light": False,
    "alarm": False,
}

pump_started_at = None
pump_cooldown_until = 0
local_failsafe = "NONE"
prev_failsafe = "NONE"
mqtt_connected = False
last_mqtt_ok = time.time()
last_ping_at = 0
last_reconnect_try = 0
client = None
sta_if = network.WLAN(network.STA_IF)


def make_client_id():
    uid = ubinascii.hexlify(machine.unique_id())
    return b"wokwi-gh-oskolkov-" + uid + b"-" + str(time.ticks_ms()).encode()


def on_off(val):
    return "ВКЛ" if val else "выкл"


def adc_to_pct(adc_obj):
    raw = adc_obj.read()
    pct = (raw / 4095.0) * 100.0
    if pct < 0.0:
        pct = 0.0
    elif pct > 100.0:
        pct = 100.0
    return round(pct, 1)


def set_buzzer(active):
    if active:
        buzzer_pwm.freq(1200)
        buzzer_pwm.duty(256)
    else:
        buzzer_pwm.duty(0)


def apply_actuators(temp_c, tank_pct):
    """Применение команд с учётом локальной Edge-защиты."""
    global pump_started_at, pump_cooldown_until, local_failsafe, prev_failsafe

    now = time.time()
    local_failsafe = "NONE"

    # Режим автономного Watchdog при долгой потере MQTT
    if not mqtt_connected and (now - last_mqtt_ok) > OFFLINE_WATCHDOG_S:
        local_failsafe = "OFFLINE_SAFE"
        req_pump = False
        req_heater = False
        req_fan = (temp_c is not None and temp_c > 32.0)
        req_light = False
        req_alarm = True
    else:
        req_pump = bool(desired.get("pump", False))
        req_heater = bool(desired.get("heater", False))
        req_fan = bool(desired.get("fan", False))
        req_light = bool(desired.get("grow_light", False))
        req_alarm = bool(desired.get("alarm", False))

    # 1. Защита помпы от сухого хода
    if req_pump and tank_pct < 10.0:
        req_pump = False
        local_failsafe = "DRY_RUN_BLOCK"

    # 2. Защита помпы от перелива / перегрева (макс 30 с + пауза 20 с)
    if now < pump_cooldown_until:
        if req_pump:
            req_pump = False
            local_failsafe = "PUMP_COOLDOWN"
    elif req_pump:
        if pump_started_at is None:
            pump_started_at = now
        elif (now - pump_started_at) >= PUMP_MAX_RUN_S:
            req_pump = False
            pump_started_at = None
            pump_cooldown_until = now + PUMP_COOLDOWN_S
            local_failsafe = "PUMP_MAX_TIME"
    else:
        pump_started_at = None

    # 3. Аппаратное взаимное исключение обогревателя и вентилятора
    if req_heater and req_fan:
        req_heater = False
        local_failsafe = "INTERLOCK_HEAT_FAN"

    if local_failsafe != prev_failsafe:
        if local_failsafe != "NONE":
            print("[ЗАЩИТА] Сработала блокировка:", FAILSAFE_RU.get(local_failsafe, local_failsafe))
        elif prev_failsafe != "NONE":
            print("[ЗАЩИТА] Блокировка снята, работа в штатном режиме")
        prev_failsafe = local_failsafe

    actual["pump"] = req_pump
    actual["heater"] = req_heater
    actual["fan"] = req_fan
    actual["grow_light"] = req_light
    actual["alarm"] = req_alarm

    pin_pump.value(1 if req_pump else 0)
    pin_heater.value(1 if req_heater else 0)
    pin_fan.value(1 if req_fan else 0)
    pin_light.value(1 if req_light else 0)
    set_buzzer(req_alarm)


def on_message(topic, msg):
    global desired, last_mqtt_ok
    last_mqtt_ok = time.time()
    try:
        data = ujson.loads(msg.decode())
        if isinstance(data, dict):
            for k in ("pump", "heater", "fan", "grow_light", "alarm"):
                if k in data:
                    desired[k] = bool(data[k])
            print(
                "[КОМАНДА] Помпа:", on_off(desired["pump"]),
                "| Обогрев:", on_off(desired["heater"]),
                "| Вент.:", on_off(desired["fan"]),
                "| Свет:", on_off(desired["grow_light"]),
                "| Сирена:", on_off(desired["alarm"]),
            )
    except Exception as e:
        print("[MQTT] Ошибка разбора входящей команды:", e)


def close_mqtt_socket():
    global client, mqtt_connected
    mqtt_connected = False
    if client is not None:
        try:
            client.sock.close()
        except Exception:
            pass
        client = None


def wifi_ensure(timeout_s=8):
    if sta_if.isconnected():
        return True
    print("[WiFi] Подключение к сети", SSID, "...")
    sta_if.active(True)
    try:
        sta_if.connect(SSID, PASSWORD)
    except OSError:
        pass
    deadline = time.time() + timeout_s
    while not sta_if.isconnected():
        if time.time() >= deadline:
            print("[WiFi] Таймаут подключения, продолжение в автономном режиме")
            return False
        time.sleep(0.25)
    print("[WiFi] Подключено, IP:", sta_if.ifconfig()[0])
    return True


def mqtt_try_connect():
    """Одна неблокирующая попытка подключения к MQTT-брокеру."""
    global client, mqtt_connected, last_mqtt_ok, last_ping_at, last_reconnect_try
    last_reconnect_try = time.time()
    if not wifi_ensure(timeout_s=8):
        close_mqtt_socket()
        return False

    close_mqtt_socket()
    try:
        print("[MQTT] Подключение к брокеру", MQTT_BROKER, "...")
        c = MQTTClient(make_client_id(), MQTT_BROKER, port=MQTT_PORT, keepalive=30)
        c.set_callback(on_message)
        lwt_payload = ujson.dumps({"status": "offline", "device_id": "esp32-greenhouse"})
        c.set_last_will(TOPIC_AVAIL, lwt_payload, retain=True, qos=1)
        c.connect()
        birth_payload = ujson.dumps({"status": "online", "device_id": "esp32-greenhouse"})
        c.publish(TOPIC_AVAIL, birth_payload, retain=True, qos=1)
        c.subscribe(TOPIC_DESIRED, qos=1)
        client = c
        mqtt_connected = True
        last_mqtt_ok = time.time()
        last_ping_at = time.time()
        print("[MQTT] Подключено! Сообщение Birth (online) отправлено.")
        return True
    except Exception as e:
        close_mqtt_socket()
        print("[MQTT] Не удалось подключиться:", e, "-> повтор через", RECONNECT_RETRY_S, "с")
        return False


print("[СИСТЕМА] Запуск прошивки умной теплицы (oskolkov)...")
mqtt_try_connect()

last_measure = 0
last_sent = 0
prev_snapshot = None
last_temp = 23.0
last_hum = 60.0

while True:
    now = time.time()

    # 1. Контроль связи Wi-Fi и MQTT + неблокирующее автопереподключение
    if not sta_if.isconnected():
        if mqtt_connected:
            print("[WiFi] Связь потеряна -> переход к автопереподключению")
            close_mqtt_socket()
    if not mqtt_connected:
        if (now - last_reconnect_try) >= RECONNECT_RETRY_S:
            if mqtt_try_connect():
                prev_snapshot = None  # сразу отправим свежее состояние после восстановления
    else:
        try:
            client.check_msg()
            if (now - last_ping_at) >= PING_INTERVAL_S:
                client.ping()
                last_ping_at = now
        except Exception as e:
            print("[MQTT] Обрыв соединения:", e, "-> автопереподключение через", RECONNECT_RETRY_S, "с")
            close_mqtt_socket()

    # 2. Опрос датчиков и применение локальной Edge-защиты (работает всегда, даже без сети!)
    if (now - last_measure) >= MEASURE_S:
        last_measure = now
        try:
            dht_sensor.measure()
            last_temp = round(dht_sensor.temperature(), 2)
            last_hum = round(dht_sensor.humidity(), 2)
        except OSError as e:
            print("[ДАТЧИК] Ошибка чтения DHT22:", e)

        soil_pct = adc_to_pct(adc_soil)
        light_pct = adc_to_pct(adc_light)
        tank_pct = adc_to_pct(adc_tank)

        apply_actuators(last_temp, tank_pct)

        snapshot = (
            last_temp,
            last_hum,
            soil_pct,
            light_pct,
            tank_pct,
            actual["pump"],
            actual["heater"],
            actual["fan"],
            actual["grow_light"],
            local_failsafe,
        )

        if mqtt_connected and (snapshot != prev_snapshot or (now - last_sent) >= HEARTBEAT_S):
            payload = ujson.dumps({
                "device_id": "esp32-greenhouse",
                "temp_c": last_temp,
                "humidity_pct": last_hum,
                "soil_moisture_pct": soil_pct,
                "light_pct": light_pct,
                "water_tank_pct": tank_pct,
                "pump_actual": actual["pump"],
                "heater_actual": actual["heater"],
                "fan_actual": actual["fan"],
                "light_actual": actual["grow_light"],
                "alarm_actual": actual["alarm"],
                "local_failsafe": local_failsafe,
                "uptime_s": now,
            })
            try:
                client.publish(TOPIC_REPORTED, payload)
                prev_snapshot = snapshot
                last_sent = now
                last_mqtt_ok = now
                print(
                    "[ОТЧЁТ] T=", last_temp, "°C | Влажн=", last_hum,
                    "% | Почва=", soil_pct, "% | Свет=", light_pct,
                    "% | Бак=", tank_pct, "% | Помпа:", on_off(actual["pump"]),
                    "| Обогр:", on_off(actual["heater"]),
                    "| Вент:", on_off(actual["fan"]),
                    "| Лампа:", on_off(actual["grow_light"]),
                )
            except Exception as e:
                print("[MQTT] Ошибка отправки телеметрии:", e, "-> автопереподключение")
                close_mqtt_socket()

    time.sleep(0.2)
