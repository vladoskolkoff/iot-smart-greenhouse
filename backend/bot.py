"""Интерактивный Telegram-бот оператора умной теплицы (oskolkov).

Возможности:
- Живое меню с Inline-кнопками без эмодзи (статус, отчёт, режим AUTO/MANUAL, выбор культуры, актуаторы, E-STOP).
- Временная авторизация оператора на 10 минут командой `/auth <PIN>`.
- Прямые команды с PIN-кодом: `/auto <PIN>`, `/manual <PIN>`, `/crop <tomato|basil|strawberry> <PIN>`,
  `/pump <on|off> <PIN>`, `/heater <on|off> <PIN>`, `/fan <on|off> <PIN>`, `/light <on|off> <PIN>`, `/estop <PIN>`.
- Безопасный HTML-формат сообщений и устойчивое автопереподключение к MQTT.
"""

import html
import json
import threading
import time

import paho.mqtt.client as mqtt
import telebot
from telebot import types

import config

if not config.TELEGRAM_BOT_TOKEN:
    raise ValueError("Не задан TELEGRAM_BOT_TOKEN в файле .env")

state_lock = threading.Lock()
latest_state: dict = {}
auth_sessions: dict[int, float] = {}
SESSION_TTL_S = 600

mqtt_client = mqtt.Client(
    mqtt.CallbackAPIVersion.VERSION2,
    client_id=f"gh-tgbot-{config.STUDENT_ID}-{int(time.time())}",
)
mqtt_client.reconnect_delay_set(min_delay=1, max_delay=15)


def on_mqtt_connect(client, userdata, flags, reason_code, properties=None):
    if reason_code == 0:
        print(f"[BOT MQTT] Подключено к {config.MQTT_BROKER}:{config.MQTT_PORT}")
        client.subscribe(config.TOPIC_STATE, qos=0)
    else:
        print(f"[BOT MQTT] Ошибка подключения: {reason_code}")


def on_mqtt_disconnect(client, userdata, disconnect_flags, reason_code, properties=None):
    if reason_code != 0:
        print(f"[BOT MQTT] Разрыв соединения (code={reason_code}), автопереподключение...")


def on_mqtt_message(client, userdata, msg):
    if msg.topic != config.TOPIC_STATE:
        return
    try:
        data = json.loads(msg.payload.decode("utf-8", errors="replace"))
        with state_lock:
            latest_state.clear()
            latest_state.update(data)
    except Exception as e:
        print(f"[BOT MQTT] Ошибка разбора state: {e}")


mqtt_client.on_connect = on_mqtt_connect
mqtt_client.on_disconnect = on_mqtt_disconnect
mqtt_client.on_message = on_mqtt_message

while True:
    try:
        mqtt_client.connect(config.MQTT_BROKER, config.MQTT_PORT, keepalive=30)
        break
    except Exception as e:
        print(f"[BOT MQTT] Ожидание брокера ({e}) -> повтор через 3 с")
        time.sleep(3)

mqtt_client.loop_start()

bot = telebot.TeleBot(config.TELEGRAM_BOT_TOKEN)


def is_authorized(chat_id: int) -> bool:
    exp = auth_sessions.get(chat_id, 0.0)
    return time.time() < exp


def publish_override(payload: dict):
    mqtt_client.publish(config.TOPIC_OVERRIDE, json.dumps(payload), qos=1)


def format_status_text(chat_id: int) -> str:
    with state_lock:
        s = dict(latest_state)

    sid = html.escape(config.STUDENT_ID)
    if not s:
        return (
            f"<b>Умная теплица (<code>{sid}</code>)</b>\n"
            f"Ожидание данных из <code>{html.escape(config.TOPIC_STATE)}</code>...\n"
            f"Убедитесь, что controller и ESP32/симулятор запущены."
        )

    online_badge = "[ONLINE]" if s.get("online") else "[OFFLINE / LWT]"
    mode = html.escape(str(s.get("mode", "-")))
    crop_ru = html.escape(str(s.get("crop_name_ru", s.get("crop", "-"))))
    tel = s.get("telemetry") or {}
    agro = s.get("agronomy") or {}
    w = s.get("weather") or {}
    alerts = s.get("alerts") or []

    t_val = tel.get("temp_c")
    h_val = tel.get("humidity_pct")
    soil_val = tel.get("soil_moisture_pct")
    light_val = tel.get("light_pct")
    tank_val = tel.get("water_tank_pct")

    def flag(b):
        return "ВКЛ" if b else "выкл"

    auth_line = "Сессия: активна" if is_authorized(chat_id) else "Сессия: закрыта (/auth &lt;PIN&gt;)"
    lines = [
        f"<b>Умная теплица (<code>{sid}</code>)</b> — <b>{online_badge}</b>",
        f"Режим: <b>{mode}</b> | Культура: <b>{crop_ru}</b> | {auth_line}",
        "",
        "<b>Показания датчиков:</b>",
        f"- Воздух: <code>{t_val:.1f} °C</code> / <code>{h_val:.0f}%</code>" if t_val is not None else "- Воздух: <code>нет данных</code>",
        f"- Почва: <code>{soil_val:.1f}%</code> | Свет: <code>{light_val:.1f}%</code> | Бак: <code>{tank_val:.1f}%</code>" if soil_val is not None else "- Почва/Бак: <code>нет данных</code>",
        f"- VPD: <code>{agro.get('vpd_kpa', '-')} кПа</code> | Точка росы: <code>{agro.get('dew_point_c', '-')} °C</code>",
        f"- SLA: <b>{agro.get('sla_pct', '-')}%</b> | Мощность: <code>{agro.get('power_kw', 0)}/{agro.get('power_limit_kw', 1.5)} кВт</code>",
        "",
        "<b>Актуаторы (факт):</b>",
        f"- Помпа: <code>{flag(tel.get('pump_actual'))}</code> | Обогрев: <code>{flag(tel.get('heater_actual'))}</code>",
        f"- Вентилятор: <code>{flag(tel.get('fan_actual'))}</code> | Свет: <code>{flag(tel.get('light_actual'))}</code>",
    ]
    if w.get("temp_c") is not None:
        lines.append(
            f"\n<b>Улица (Open-Meteo):</b> <code>{w['temp_c']} °C</code>, осадки <code>{w.get('precip_prob_pct', 0)}%</code>"
        )
    if alerts:
        safe_alerts = "; ".join(html.escape(str(a)) for a in alerts)
        lines.append(f"\n<b>Предупреждения:</b> {safe_alerts}")
    if tel.get("local_failsafe") and tel.get("local_failsafe") != "NONE":
        lines.append(f"<b>ESP32 Failsafe:</b> <code>{html.escape(str(tel.get('local_failsafe')))}</code>")
    return "\n".join(lines)


def build_keyboard() -> types.InlineKeyboardMarkup:
    with state_lock:
        s = dict(latest_state)
    tel = s.get("telemetry") or {}
    mode = s.get("mode", "AUTO")
    crop = s.get("crop", "tomato")

    kb = types.InlineKeyboardMarkup(row_width=3)
    kb.add(
        types.InlineKeyboardButton("Обновить", callback_data="act:refresh"),
        types.InlineKeyboardButton("Отчёт", callback_data="act:report"),
        types.InlineKeyboardButton(
            f"{'[*] ' if mode == 'AUTO' else ''}AUTO", callback_data="mode:AUTO"
        ),
    )
    kb.add(
        types.InlineKeyboardButton(
            f"{'[*] ' if crop == 'tomato' else ''}Томаты", callback_data="crop:tomato"
        ),
        types.InlineKeyboardButton(
            f"{'[*] ' if crop == 'basil' else ''}Базилик", callback_data="crop:basil"
        ),
        types.InlineKeyboardButton(
            f"{'[*] ' if crop == 'strawberry' else ''}Клубника", callback_data="crop:strawberry"
        ),
    )
    kb.add(
        types.InlineKeyboardButton(
            f"Помпа ({'ВКЛ' if tel.get('pump_actual') else 'выкл'})",
            callback_data=f"dev:pump:{0 if tel.get('pump_actual') else 1}",
        ),
        types.InlineKeyboardButton(
            f"Обогрев ({'ВКЛ' if tel.get('heater_actual') else 'выкл'})",
            callback_data=f"dev:heater:{0 if tel.get('heater_actual') else 1}",
        ),
    )
    kb.add(
        types.InlineKeyboardButton(
            f"Вентилятор ({'ВКЛ' if tel.get('fan_actual') else 'выкл'})",
            callback_data=f"dev:fan:{0 if tel.get('fan_actual') else 1}",
        ),
        types.InlineKeyboardButton(
            f"Лампа ({'ВКЛ' if tel.get('light_actual') else 'выкл'})",
            callback_data=f"dev:grow_light:{0 if tel.get('light_actual') else 1}",
        ),
    )
    kb.add(
        types.InlineKeyboardButton(
            f"{'[*] ' if mode == 'MANUAL' else ''}MANUAL", callback_data="mode:MANUAL"
        ),
        types.InlineKeyboardButton("E-STOP", callback_data="act:estop"),
    )
    return kb


@bot.message_handler(commands=["start", "help"])
def cmd_help(message):
    sid = html.escape(config.STUDENT_ID)
    text = (
        f"<b>Бот управления умной теплицей (<code>{sid}</code>)</b>\n"
        f"Ваш Chat ID: <code>{message.chat.id}</code>\n\n"
        "<b>Основные команды:</b>\n"
        "- <code>/status</code> — панель статуса и Inline-пульт управления\n"
        "- <code>/report</code> — сводный отчёт за смену (SLA, энергия, поливы)\n"
        "- <code>/auth &lt;PIN&gt;</code> — открыть 10-мин сессию для Inline-кнопок\n"
        "- <code>/logout</code> — закрыть сессию\n\n"
        "<b>Прямые команды с PIN-кодом:</b>\n"
        "- <code>/auto &lt;PIN&gt;</code>, <code>/manual &lt;PIN&gt;</code>, <code>/estop &lt;PIN&gt;</code>\n"
        "- <code>/crop &lt;tomato|basil|strawberry&gt; &lt;PIN&gt;</code>\n"
        "- <code>/pump &lt;on|off&gt; &lt;PIN&gt;</code>, <code>/heater &lt;on|off&gt; &lt;PIN&gt;</code>\n"
        "- <code>/fan &lt;on|off&gt; &lt;PIN&gt;</code>, <code>/light &lt;on|off&gt; &lt;PIN&gt;</code>"
    )
    bot.reply_to(message, text, parse_mode="HTML")


@bot.message_handler(commands=["status"])
def cmd_status(message):
    bot.send_message(
        message.chat.id,
        format_status_text(message.chat.id),
        parse_mode="HTML",
        reply_markup=build_keyboard(),
    )


@bot.message_handler(commands=["report"])
def cmd_report(message):
    with state_lock:
        s = dict(latest_state)
    agro = s.get("agronomy") or {}
    sec = s.get("security") or {}
    sid = html.escape(config.STUDENT_ID)
    text = (
        f"<b>Отчёт теплицы (<code>{sid}</code>)</b>\n"
        f"- Культура: <b>{html.escape(str(s.get('crop_name_ru', '-')))}</b> (<code>{html.escape(str(s.get('mode', '-')))}</code>)\n"
        f"- SLA соблюдения климата: <b>{agro.get('sla_pct', '-')}%</b>\n"
        f"- Накопленная энергия: <code>{agro.get('energy_kwh', 0)} кВт·ч</code>\n"
        f"- Циклов полива: <code>{agro.get('irrigation_count', 0)}</code>\n"
        f"- Аномалия датчиков: <code>{html.escape(str(agro.get('anomaly', 'OK')))}</code>\n"
        f"- Отклонённых пакетов: <code>{sec.get('bad_packets', 0)}</code>"
    )
    bot.reply_to(message, text, parse_mode="HTML")


@bot.message_handler(commands=["auth"])
def cmd_auth(message):
    parts = message.text.strip().split()
    if len(parts) < 2:
        bot.reply_to(message, "Использование: <code>/auth &lt;PIN&gt;</code>", parse_mode="HTML")
        return
    pin = parts[1].strip()
    if pin != config.OPERATOR_PIN:
        publish_override({"pin": pin, "action": "SET_MODE", "mode": "AUTO", "source": "telegram-auth"})
        bot.reply_to(message, "Неверный PIN-код. Попытка зафиксирована контроллером.")
        return
    auth_sessions[message.chat.id] = time.time() + SESSION_TTL_S
    bot.reply_to(message, "Авторизация успешна (сессия на 10 мин). Отправляю пульт:")
    bot.send_message(
        message.chat.id,
        format_status_text(message.chat.id),
        parse_mode="HTML",
        reply_markup=build_keyboard(),
    )


@bot.message_handler(commands=["logout"])
def cmd_logout(message):
    auth_sessions.pop(message.chat.id, None)
    bot.reply_to(message, "Операторская сессия завершена.")


def _require_pin_arg(message, expected_args: int = 1) -> list[str] | None:
    parts = message.text.strip().split()[1:]
    if len(parts) < expected_args:
        return None
    return parts


@bot.message_handler(commands=["auto", "manual", "estop"])
def cmd_mode_pin(message):
    cmd = message.text.strip().split()[0].lstrip("/").upper()
    args = _require_pin_arg(message, 1)
    if not args:
        bot.reply_to(message, f"Укажите PIN: <code>/{cmd.lower()} &lt;PIN&gt;</code>", parse_mode="HTML")
        return
    pin = args[0]
    if cmd == "ESTOP":
        publish_override({"pin": pin, "action": "ESTOP", "source": "telegram-cmd"})
    else:
        publish_override({"pin": pin, "action": "SET_MODE", "mode": cmd, "source": "telegram-cmd"})
    bot.reply_to(
        message,
        f"Команда <code>{cmd}</code> отправлена в <code>{html.escape(config.TOPIC_OVERRIDE)}</code>.",
        parse_mode="HTML",
    )


@bot.message_handler(commands=["crop"])
def cmd_crop(message):
    args = _require_pin_arg(message, 2)
    if not args or args[0].lower() not in config.CROP_PRESETS:
        bot.reply_to(
            message,
            "Пример: <code>/crop tomato 7749</code> (tomato | basil | strawberry)",
            parse_mode="HTML",
        )
        return
    crop, pin = args[0].lower(), args[1]
    publish_override({"pin": pin, "action": "SET_CROP", "crop": crop, "source": "telegram-cmd"})
    bot.reply_to(message, f"Запрос смены культуры на <code>{crop}</code> отправлен.", parse_mode="HTML")


@bot.message_handler(commands=["pump", "heater", "fan", "light"])
def cmd_actuator(message):
    raw_cmd = message.text.strip().split()[0].lstrip("/").lower()
    actuator = "grow_light" if raw_cmd == "light" else raw_cmd
    args = _require_pin_arg(message, 2)
    if not args or args[0].lower() not in ("on", "off"):
        bot.reply_to(message, f"Пример: <code>/{raw_cmd} on 7749</code>", parse_mode="HTML")
        return
    val = args[0].lower() == "on"
    pin = args[1]
    publish_override(
        {"pin": pin, "action": "SET_ACTUATOR", "actuator": actuator, "value": val, "source": "telegram-cmd"}
    )
    bot.reply_to(
        message,
        f"Команда <code>{actuator} -&gt; {'ON' if val else 'OFF'}</code> отправлена в <code>{html.escape(config.TOPIC_OVERRIDE)}</code>.",
        parse_mode="HTML",
    )


@bot.callback_query_handler(func=lambda call: True)
def on_callback(call):
    chat_id = call.message.chat.id
    data = call.data or ""

    if data == "act:refresh":
        bot.answer_callback_query(call.id, "Обновлено")
        try:
            bot.edit_message_text(
                format_status_text(chat_id),
                chat_id,
                call.message.message_id,
                parse_mode="HTML",
                reply_markup=build_keyboard(),
            )
        except Exception:
            pass
        return

    if data == "act:report":
        bot.answer_callback_query(call.id)
        cmd_report(call.message)
        return

    if not is_authorized(chat_id):
        bot.answer_callback_query(call.id, "Сначала выполните /auth <PIN>", show_alert=True)
        return

    pin = config.OPERATOR_PIN
    if data.startswith("mode:"):
        mode = data.split(":", 1)[1]
        publish_override({"pin": pin, "action": "SET_MODE", "mode": mode, "source": "telegram-ui"})
        bot.answer_callback_query(call.id, f"Режим -> {mode}")
    elif data.startswith("crop:"):
        crop = data.split(":", 1)[1]
        publish_override({"pin": pin, "action": "SET_CROP", "crop": crop, "source": "telegram-ui"})
        bot.answer_callback_query(call.id, f"Культура -> {crop}")
    elif data.startswith("dev:"):
        _, dev, val_s = data.split(":")
        val = (val_s == "1")
        publish_override(
            {"pin": pin, "action": "SET_ACTUATOR", "actuator": dev, "value": val, "source": "telegram-ui"}
        )
        bot.answer_callback_query(call.id, f"{dev} -> {'ВКЛ' if val else 'выкл'}")
    elif data == "act:estop":
        publish_override({"pin": pin, "action": "ESTOP", "source": "telegram-ui"})
        bot.answer_callback_query(call.id, "E-STOP активирован!", show_alert=True)

    time.sleep(0.35)
    try:
        bot.edit_message_text(
            format_status_text(chat_id),
            chat_id,
            call.message.message_id,
            parse_mode="HTML",
            reply_markup=build_keyboard(),
        )
    except Exception:
        pass


if __name__ == "__main__":
    print(f"[BOT] Запуск Telegram-бота теплицы для student_id={config.STUDENT_ID}...")
    try:
        bot.infinity_polling(timeout=30, long_polling_timeout=20)
    finally:
        mqtt_client.loop_stop()
        mqtt_client.disconnect()
