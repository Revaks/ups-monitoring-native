"""Вариация значений для эмулятора ИБП (tests/emulator.py): сценарий или дрейф.

Строка данных (.snmprec):  <OID>|<тег>:upsrandom|<параметры через запятую>

Два режима, задаются параметрами записи:

* сценарий — `metric=<имя метрики>,state=<файл состояния>`. Значение считается
  из состояния устройства (от сети / от батареи / байпас) так, чтобы метрики не
  противоречили друг другу: на батарее входное напряжение равно нулю, заряд и
  остаток падают, счётчик секунд на батарее растёт. Состояние меняет
  `emulator.py set`, агент подхватывает его при следующем опросе.
* дрейф — `min=,max=,step=` (и необязательно `start=`): случайное блуждание
  небольшими шагами в заданных границах, значения метрик независимы.

Встроенный модуль `numeric` возвращает дробные числа, а Gauge32/Counter32 их не
принимают — pysnmp отвечает «'float' object cannot be interpreted as an
integer», и OID пропадает из ответа. Здесь значения строго целые.
"""

import json
import os
import random
import signal
import time

# Полная автономия при текущей нагрузке: столько минут ИБП работает от батареи
# со 100 % заряда. Остаток и заряд пропорциональны: 50 % заряда — половина.
DEFAULT_RUNTIME = 40

# Насколько заряд восстанавливается после возвращения сети, процентов в час.
DEFAULT_RECHARGE = 60

# Частота в UPS-MIB — в десятых долях герца: 500 = 50,0 Гц.
MAINS_FREQUENCY = 500

STATES = ("mains", "battery", "bypass")


def init(options="", mode="variating", **context):
    if mode == "variating":
        random.seed()


def shutdown(**context):
    pass


def charge_now(st, now=None):
    """Заряд в процентах для состояния `st` в момент `now`.

    Та же формула, что и в variate(): по ней emulator.py считает заряд на момент
    переключения, чтобы он не прыгал.
    """
    now = time.time() if now is None else now
    elapsed = max(0.0, now - float(st.get("since", now)))
    charge = float(st.get("charge", 100))
    if st.get("state") == "battery":
        return max(0.0, charge - 100.0 * elapsed / (float(st.get("runtime", DEFAULT_RUNTIME)) * 60.0))
    if st.get("state") == "bypass":
        return min(100.0, charge)
    return min(100.0, charge + float(st.get("recharge", DEFAULT_RECHARGE)) * elapsed / 3600.0)


def _settings(value):
    """Разбирает параметры записи: 'metric=upsX,state=/tmp/1165.json'."""
    parsed = {}
    for part in (value or "").split(","):
        key, _, val = part.partition("=")
        key = key.strip()
        if key:
            try:
                parsed[key] = int(val)
            except ValueError:
                parsed[key] = val
    return parsed


def _read_state(name):
    """Состояние устройства; пустой словарь — как «от сети, заряжен».

    В записи лежит только имя файла, каталог emulator.py передаёт агенту в
    переменной UPS_EMULATOR_STATE_DIR.
    """
    path = os.path.join(os.environ.get("UPS_EMULATOR_STATE_DIR", ""), name)
    try:
        with open(path, encoding="utf-8") as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        return {}
    return st if isinstance(st, dict) else {}


def _wobble(ctx, base, amp, step=1):
    """Небольшое случайное блуждание вокруг base — показания «живые»."""
    current = ctx.get("wobble", base) + random.randint(-step, step)
    if abs(current - base) > amp:
        current = base
    ctx["wobble"] = current
    return current


def _scenario(settings, ctx):
    st = _read_state(settings.get("state", ""))
    now = time.time()
    mode = st.get("state", "mains")
    elapsed = max(0.0, now - float(st.get("since", now)))
    charge = charge_now(st, now)
    runtime = float(st.get("runtime", DEFAULT_RUNTIME))
    load = int(st.get("load", 35))
    power = int(st.get("rated_w", 3000)) * load // 100      # Вт
    current = power * 10 // 220                             # 0,1 А

    if mode == "battery" and charge <= 0.0:
        # Батарея села: ИБП выключил выход, его SNMP-карта обесточена и больше
        # не отвечает. Замораживаем агент — на дашборде это «нет связи», как у
        # настоящего ИБП после разряда. Вернуть его можно командой
        # `emulator.py set <имя> mains`: после SIGSTOP выполнение продолжится
        # здесь уже с новым состоянием.
        os.kill(os.getpid(), signal.SIGSTOP)
        return _scenario(settings, ctx)

    if mode == "battery":
        source, on_battery, input_voltage = 5, int(elapsed), 0
        status = 2 if charge > 25 else (3 if charge > 0 else 4)
    elif mode == "bypass":
        source, on_battery, input_voltage = 4, 0, 230
        status = 2 if charge > 20 else 3
    else:
        # сразу после отключения почти пустая батарея ещё сообщает batteryLow
        source, on_battery, input_voltage = 3, 0, 230
        status = 2 if charge > 20 else 3

    values = {
        "upsInputLineBads": int(st.get("line_bads", 0)),
        "upsAlarmsPresent": 1 if status >= 3 else 0,
        "upsBatteryStatus": status,
        "upsSecondsOnBattery": on_battery,
        "upsEstimatedMinutesRemaining": int(round(charge / 100.0 * runtime)),
        "upsEstimatedChargeRemaining": int(round(charge)),
        "upsBatteryVoltage": int(round(54.0 - (100.0 - charge) * 0.04)) + _wobble(ctx, 0, 1),
        "upsBatteryCurrent": power // 48 if mode == "battery" else 0,
        "upsBatteryTemperature": _wobble(ctx, 27 if mode != "battery" else 30, 1),
        "upsInputVoltage": (input_voltage + _wobble(ctx, 0, 2)) if input_voltage else 0,
        "upsInputCurrent": current if input_voltage else 0,
        "upsInputFrequency": MAINS_FREQUENCY if input_voltage else 0,
        "upsOutputVoltage": (220 if mode == "battery" else input_voltage) + _wobble(ctx, 0, 1),
        "upsOutputCurrent": current,
        "upsOutputPower": power,
        "upsOutputPercentLoad": load + _wobble(ctx, 0, 1),
        "upsOutputSource": source,
        "upsOutputFrequency": MAINS_FREQUENCY + _wobble(ctx, 0, 1),
    }
    return values[settings["metric"]]


def _drift(settings, ctx):
    """Случайное блуждание в границах [min, max] шагами до step."""
    low = settings.get("min", 0)
    high = settings.get("max", 100)
    step = max(1, settings.get("step", max(1, (high - low) // 20)))
    if "value" not in ctx:
        ctx["value"] = settings.get("start", random.randint(low, high))
    current = ctx["value"] + random.randint(-step, step)
    # упёрлись в границу — отскакиваем внутрь диапазона, а не залипаем на краю
    if current < low:
        current = low + random.randint(0, step)
    elif current > high:
        current = high - random.randint(0, step)
    ctx["value"] = max(low, min(high, current))
    return ctx["value"]


def variate(oid, tag, value, **context):
    # Как во встроенных модулях: запись не совпала точно и это не обход —
    # отдаём её без изменений.
    if not context["nextFlag"] and not context["exactMatch"]:
        return context["origOid"], tag, context["errorStatus"]

    if context["setFlag"]:
        return context["origOid"], tag, context["errorStatus"]

    if "settings" not in recordContext:
        recordContext["settings"] = _settings(value)
    settings = recordContext["settings"]
    if "metric" in settings:
        return oid, tag, _scenario(settings, recordContext)
    return oid, tag, _drift(settings, recordContext)
