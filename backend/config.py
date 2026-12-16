"""Общая конфигурация итогового проекта «Умная теплица (oskolkov)»."""

import os
from dotenv import load_dotenv

load_dotenv()

STUDENT_ID = os.getenv("STUDENT_ID", "oskolkov").strip()
OPERATOR_PIN = os.getenv("OPERATOR_PIN", "7749").strip()

MQTT_BROKER = os.getenv("MQTT_BROKER", "mqtt-dashboard.com").strip()
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_PREFIX = os.getenv("MQTT_PREFIX", f"fefu/{STUDENT_ID}/greenhouse").strip().rstrip("/")

TOPIC_AVAIL = f"{MQTT_PREFIX}/availability"
TOPIC_REPORTED = f"{MQTT_PREFIX}/reported"
TOPIC_DESIRED = f"{MQTT_PREFIX}/desired"
TOPIC_OVERRIDE = f"{MQTT_PREFIX}/override"
TOPIC_STATE = f"{MQTT_PREFIX}/state"

INFLUX_URL = os.getenv("INFLUX_URL", "http://influxdb:8086").strip()
INFLUX_ORG = os.getenv("INFLUX_ORG", "fefu").strip()
INFLUX_BUCKET = os.getenv("INFLUX_BUCKET", "greenhouse_telemetry").strip()
INFLUX_TOKEN = os.getenv("INFLUX_TOKEN", "").strip()

WEATHER_LAT = float(os.getenv("WEATHER_LAT", "43.1155"))
WEATHER_LON = float(os.getenv("WEATHER_LON", "131.8855"))

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

# Энергобюджет теплицы (кВт)
POWER_BASE_KW = 0.10
POWER_RATINGS_KW = {
    "heater": 1.00,
    "grow_light": 0.40,
    "pump": 0.30,
    "fan": 0.20,
}
POWER_LIMIT_KW = 1.50

# Агро-профили культур (пресеты для теплицы)
CROP_PRESETS = {
    "tomato": {
        "name_ru": "Томаты",
        "temp_low": 21.0,
        "temp_high": 26.0,
        "hum_low": 55.0,
        "hum_high": 75.0,
        "soil_low": 45.0,
        "soil_high": 68.0,
        "light_low": 45.0,
        "light_high": 75.0,
        "vpd_min": 0.7,
        "vpd_max": 1.3,
    },
    "basil": {
        "name_ru": "Базилик",
        "temp_low": 22.0,
        "temp_high": 27.5,
        "hum_low": 50.0,
        "hum_high": 70.0,
        "soil_low": 50.0,
        "soil_high": 75.0,
        "light_low": 55.0,
        "light_high": 85.0,
        "vpd_min": 0.6,
        "vpd_max": 1.2,
    },
    "strawberry": {
        "name_ru": "Клубника",
        "temp_low": 18.0,
        "temp_high": 23.0,
        "hum_low": 60.0,
        "hum_high": 78.0,
        "soil_low": 55.0,
        "soil_high": 78.0,
        "light_low": 40.0,
        "light_high": 70.0,
        "vpd_min": 0.5,
        "vpd_max": 1.1,
    },
}
