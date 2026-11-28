#!/usr/bin/env python3
"""Виртуальные ИБП: демо-стенд и проверка дашбордов без настоящих устройств.

Поднимает SNMP-агентов (snmpsim), каждый — «свой» ИБП с метриками UPS-MIB.
Список OID берётся из snmp.yml проекта: эмулируется ровно то, что стек
опрашивает. Агенты слушают 127.0.0.1, поэтому стек опрашивает их как
«IP:порт» — порт 161 без прав root занять нельзя.

Два списка устройств — как два файла целей:

* здания — ИБП коммутационных узлов, `targets.yml`. Значения метрик блуждают
  независимо в правдоподобных границах: «живой» парк, где бывает всё подряд.
* серверная (ЦОД) — `targets-dc.json`. Значения связаны сценарием: от сети,
  от батареи (заряд и остаток падают), байпас, нет связи. Сценарий меняется на
  лету командой `set` — так видно, как дашборд подсвечивает ИБП.

Примеры:

  emulator.py up                    окружение, данные, агенты и файлы целей
  emulator.py down                  остановить агентов
  emulator.py status                кто отвечает и в каком состоянии
  emulator.py targets               только перезаписать файлы целей
  emulator.py set Шкаф 08 battery   переключить ИБП (mains | battery | bypass |
                                    off | on); --charge N — заряд в %
  emulator.py demo                  вернуть стартовый сценарий

Стек опрашивает ИБП раз в минуту (scrape_interval), дашборд обновляется раз в
30 секунд — переключение видно примерно через минуту.
"""

import argparse
import importlib.util
import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
# pysmi нужен агенту при старте, но snmpsim объявляет его только зависимостью
# для разработчиков — без явной установки агент падает с «No module named pysmi».
SNMPSIM = ("snmpsim==1.2.2", "pysmi")
DEFAULT_BASE_PORT = 1161
LISTEN_HOST = "127.0.0.1"

# --------------------------------------------------------------------- состав
# Карточки NetAgent обычно отдают стандартный UPS-MIB (RFC 1628) и свою ветку
# 1.3.6.1.4.1.935. Эмулируем и то, и другое.

# Здания: ИБП коммутационных узлов (targets.yml), случайное блуждание значений.
BUILDINGS = [
    {
        "name": "UPS-01", "site": "Площадка №1", "location": "Узел №1",
        "manufacturer": "Powercom", "model": "IMD-3000", "firmware": "v1.38",
        "agent": "NetAgent II v1.35",
    },
    {
        "name": "UPS-02", "site": "Площадка №1", "location": "Серверная, стойка A",
        "manufacturer": "APC", "model": "Smart-UPS 3000", "firmware": "v2.1",
        "agent": "NetAgent II v1.35",
    },
    {
        "name": "UPS-03", "site": "Площадка №2", "location": "Узел №1",
        "manufacturer": "Ippon", "model": "Innova G2 3000", "firmware": "v1.12",
        "agent": "NetAgent Mini v1.20",
    },
    {
        "name": "UPS-04", "site": "Площадка №2", "location": "Серверная, стойка B",
        "manufacturer": "Powercom", "model": "MAC-1500", "firmware": "v1.38",
        "agent": "NetAgent Mini v1.20",
    },
]

# Серверная (ЦОД): targets-dc.json, сценарий вместо случайного блуждания.
# Стартовый сценарий показывает все состояния дашборда разом: большинство от
# сети, один с почти пустой батареей после отключения, два на батарее, один на
# байпасе, один не отвечает. Кроме паспорта устройства:
#   state     — mains (по умолчанию) | battery | bypass | off (не отвечает)
#   charge    — заряд на момент запуска, % (по умолчанию 100)
#   runtime   — полная автономия при текущей нагрузке, мин (по умолчанию 40)
#   load      — нагрузка, % (по умолчанию 35)
#   no_ident  — устройство не отдаёт upsIdent* (необязательные OID)
DC_SITE = "ЦОД"


def dc(name, row, manufacturer, model, **scenario):
    return {
        "name": name, "site": DC_SITE, "location": row,
        "manufacturer": manufacturer, "model": model,
        "firmware": scenario.pop("firmware", "v2.1"), "agent": "NetAgent II v1.35",
        **scenario,
    }


DATACENTER = [
    dc("Шкаф 01", "Ряд 1", "APC", "Smart-UPS SRT 3000", load=28),
    dc("Шкаф 02", "Ряд 1", "Eaton", "9PX 3000", load=31),
    dc("Шкаф 03", "Ряд 1", "CyberPower", "OL3000RT", load=24),
    dc("Шкаф 04", "Ряд 1", "APC", "Smart-UPS SRT 5000", load=62),
    dc("Шкаф 05", "Ряд 2", "Ippon", "Innova G2 3000", load=22, no_ident=True),
    dc("Шкаф 06", "Ряд 2", "Delta", "Ultron HPH 3kVA", load=27),
    # заряжается медленно (5 % в час): «низкий заряд при питании от сети»
    # остаётся на плитке дашборда дольше часа
    dc("Шкаф 07", "Ряд 2", "APC", "Smart-UPS SRT 3000", load=33, charge=14, recharge=5),
    dc("Шкаф 08", "Ряд 2", "Eaton", "9PX 3000", load=30, state="battery", charge=68, runtime=60),
    dc("Шкаф 09", "Ряд 3", "Schneider", "Galaxy 3500", load=36, state="battery", charge=16, runtime=60),
    dc("Шкаф 10", "Ряд 3", "APC", "Symmetra LX", load=40, state="bypass"),
    dc("Шкаф 11", "Ряд 3", "APC", "Smart-UPS SRT 3000", load=25, state="off"),
    dc("Шкаф 12", "Ряд 3", "CyberPower", "OL3000RT", load=29),
]

# Профиль значений для зданий по имени метрики из snmp.yml: (min, max, шаг за
# тик). Границы выбраны правдоподобно, чтобы счётчики дашборда оживали: заряд
# иногда падает ниже 50 %, нагрузка иногда выше 80 %, бывают тревоги.
RANDOM_PROFILES = {
    "upsInputLineBads": (0, 2, 1),
    "upsAlarmsPresent": (0, 3, 1),
    "upsBatteryStatus": (2, 4, 1),
    "upsSecondsOnBattery": (0, 900, 60),
    "upsEstimatedMinutesRemaining": (8, 90, 4),
    "upsEstimatedChargeRemaining": (20, 100, 4),
    "upsBatteryVoltage": (48, 56, 1),
    "upsBatteryCurrent": (1, 15, 1),
    "upsBatteryTemperature": (18, 40, 1),
    "upsInputVoltage": (205, 235, 2),
    "upsInputCurrent": (1, 12, 1),
    "upsInputFrequency": (49, 51, 1),
    "upsOutputVoltage": (214, 232, 2),
    "upsOutputCurrent": (1, 12, 1),
    "upsOutputPower": (200, 2400, 60),
    "upsOutputPercentLoad": (8, 95, 4),
    "upsOutputSource": (3, 5, 1),
    "upsOutputFrequency": (49, 51, 1),
}

# Жёсткие границы: разброс между устройствами не должен выводить значение за
# пределы, которые бывают у настоящего ИБП (заряд 101 % выглядел бы поломкой).
PROFILE_LIMITS = {
    "upsEstimatedChargeRemaining": (5, 100),
    "upsOutputPercentLoad": (0, 100),
    "upsBatteryStatus": (1, 4),
    "upsOutputSource": (1, 9),
    "upsInputFrequency": (45, 55),
    "upsOutputFrequency": (45, 55),
    "upsAlarmsPresent": (0, 8),
    "upsInputLineBads": (0, 20),
    "upsBatteryTemperature": (5, 60),
    "upsEstimatedMinutesRemaining": (1, 240),
}

# Ветка NetAgent/Powercom (1.3.6.1.4.1.935) — для реалистичности: если кто-то
# пойдёт snmpwalk'ом по родной ветке карты, она тоже ответит.
NETAGENT_STATIC = [
    ("1.3.6.1.4.1.935.1.1.1.1.1.0", "manufacturer"),
    ("1.3.6.1.4.1.935.1.1.1.1.2.0", "model"),
]


# ------------------------------------------------------------------ окружение
def step(msg):
    print(f"\n{msg}", flush=True)


def die(msg, code=1):
    print(f"\nошибка: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def script_name():
    return Path(sys.argv[0]).name


def load_variation():
    """Модуль вариации как обычный Python-модуль: его charge_now() нужна, чтобы
    заряд не прыгал при переключении состояния."""
    path = TESTS / "variation" / "upsrandom.py"
    spec = importlib.util.spec_from_file_location("upsrandom", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ensure_venv(opts):
    """Виртуальное окружение со snmpsim; создаётся при первом запуске."""
    responder = opts.venv / "bin" / "snmpsim-command-responder"
    broken = subprocess.run([str(responder), "--help"], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL).returncode if responder.is_file() else 1
    if not broken:
        return responder
    step(f"Ставлю {', '.join(SNMPSIM)} в {opts.venv} (нужен интернет, только при первом запуске)")
    try:
        if not (opts.venv / "bin" / "pip").is_file():
            subprocess.run([sys.executable, "-m", "venv", str(opts.venv)], check=True)
        pip = opts.venv / "bin" / "pip"
        subprocess.run([str(pip), "install", "--quiet", "--disable-pip-version-check", *SNMPSIM],
                       check=True)
    except subprocess.CalledProcessError:
        die(f"не получилось создать окружение в {opts.venv}. Для python3 -m venv нужен модуль "
            f"ensurepip: Debian/Ubuntu — apt install python3-venv, Arch — pacman -S python-pip.\n"
            f"Готовое окружение можно указать: --venv /путь/к/venv")
    if not responder.is_file():
        die(f"в {opts.venv} нет bin/snmpsim-command-responder после установки")
    return responder


# ---------------------------------------------------------------------- данные
def parse_snmp_yml(path):
    """[(имя, oid)] из блока metrics: эмулируется всё, что модуль получает
    и walk'ом, и get'ом."""
    metrics, current = [], None
    for line in path.read_text(encoding="utf-8").splitlines():
        name = re.match(r"^\s*- name:\s*(\S+)", line)
        if name:
            current = {"name": name.group(1)}
            metrics.append(current)
            continue
        if current is None:
            continue
        oid = re.match(r"^\s*oid:\s*(\S+)", line)
        if oid and "oid" not in current:
            current["oid"] = oid.group(1)
    return [(m["name"], m["oid"]) for m in metrics if "oid" in m]


def build_records(device, metrics, scenario, state_file):
    """Строки .snmprec для одного устройства.

    Все изменяемые значения — Gauge32 (тег 66): snmpsim не отвечает на запрос
    целиком, если модуль вариации вернул Counter32, даже если он объявлен в
    snmp.yml как counter. Экспортёру достаточно целого числа.
    """
    lines = []
    for name, oid in metrics:
        full = oid if oid.endswith(".0") else oid + ".1"  # таблицы: одна линия
        if name.startswith("upsIdent"):
            # у карт NetAgent поле имени часто пустое — не отдаём его вовсе
            static = {
                "upsIdentManufacturer": device["manufacturer"],
                "upsIdentModel": device["model"],
                "upsIdentUPSSoftwareVersion": device["firmware"],
                "upsIdentAgentSoftwareVersion": device["agent"],
                "upsIdentName": device.get("ident_name", ""),
            }.get(name)
            if static and not device.get("no_ident"):
                lines.append(f"{full}|4|{static}")
        elif scenario:
            lines.append(f"{full}|66:upsrandom|metric={name},state={state_file}")
        else:
            low, high, step_ = RANDOM_PROFILES[name]
            # разброс по устройствам, чтобы парк не выглядел близнецами
            shift = random.Random(f"{device['name']}-seed").randint(-3, 3)
            low, high = max(0, low + shift), min(65535, high + shift)
            if name in PROFILE_LIMITS:
                hard_low, hard_high = PROFILE_LIMITS[name]
                low, high = max(low, hard_low), min(high, hard_high)
            if high - low < step_ * 2:
                high = low + step_ * 2
            lines.append(f"{full}|66:upsrandom|min={low},max={high},step={step_}")
    for oid, key in NETAGENT_STATIC:
        lines.append(f"{oid}|4|{device[key]}")
    # По возрастанию OID: snmpsim отдаёт записи в порядке файла. В snmp.yml
    # метрики перечислены не по порядку (напряжение, ток, частота), и без
    # сортировки обход идёт «вперёд-назад» — snmp_exporter обрывает его на
    # первом же OID, который меньше предыдущего, и метрики пропадают.
    lines.sort(key=lambda line: tuple(map(int, line.split("|", 1)[0].split("."))))
    return lines


def initial_state(device, now, variation):
    return {
        "state": device["state"] if device.get("state") in variation.STATES else "mains",
        "since": now,
        "charge": device.get("charge", 100),
        "runtime": device.get("runtime", variation.DEFAULT_RUNTIME),
        "load": device.get("load", 35),
        "rated_w": device.get("rated_w", 3000),
        "recharge": device.get("recharge", variation.DEFAULT_RECHARGE),
        "line_bads": 0,
    }


def all_devices(opts):
    """Все устройства с портами: здания с base_port, затем серверная."""
    port = opts.base_port
    for group, scenario in ((BUILDINGS, False), (DATACENTER, True)):
        for device in group:
            yield dict(device, port=port, scenario=scenario)
            port += 1


def find_device(opts, name):
    return next((d for d in all_devices(opts) if d["name"] == name), None)


# ------------------------------------------------------------------ файлы целей
TARGETS_HEADER = """\
# =====================================================================
# СПИСОК ИБП — ДЕМО-СТЕНД
# =====================================================================
# Создано tests/emulator.py. Это виртуальные ИБП (эмулятор SNMP) на
# 127.0.0.1, а не настоящие устройства: стек опрашивает их по
# IP:порт, потому что порт 161 требует прав root.
#
# Здесь ИБП зданий — коммутационные узлы. Серверная (ЦОД) — в
# targets-dc.json, её дашборд — «ИБП — серверная».
# =====================================================================

"""


def backup_if_changed(path, text):
    """Перед перезаписью чужого файла — копия с меткой времени: в targets.yml
    на настоящем сервере лежит список настоящих ИБП."""
    if not (path.is_file() and path.read_text(encoding="utf-8") != text):
        return
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    serial = 0
    while backup.exists():
        serial += 1
        backup = path.with_name(f"{path.name}.bak-{stamp}-{serial}")
    shutil.copy2(path, backup)
    print(f"  прежний {path.name} сохранён: {backup.name}")


def write_targets(opts):
    """Файлы целей: здания — targets.yml, серверная — targets-dc.json."""
    lines = [TARGETS_HEADER]
    groups = []
    for device in all_devices(opts):
        address = f"{LISTEN_HOST}:{device['port']}"
        if device["scenario"]:
            groups.append({
                "targets": [address],
                "labels": {
                    "site": device["site"],
                    "ups_name": device["name"],
                    "location": device["location"],
                },
            })
            continue
        lines += [
            f"# --- {device['site']}: {device['name']} ---",
            "- targets:",
            f"    - {address}",
            "  labels:",
            f"    site: '{device['site']}'",
            f"    ups_name: '{device['name']}'",
            f"    location: '{device['location']}'",
            "",
        ]
    files = (
        ("targets.yml", "\n".join(lines)),
        ("targets-dc.json", json.dumps(groups, ensure_ascii=False, indent=2) + "\n"),
    )

    if not opts.install_dir_given and not (opts.install_dir / ".env").is_file():
        # каталог по умолчанию — корень репозитория; без .env это не рабочий
        # стек, а чистый клон: не трогаем его шаблон targets.yml
        print(f"\nФайлы целей не записаны: {opts.install_dir} — не каталог стека (нет .env).")
        print("Укажите, куда писать: --install-dir /opt/ups-monitoring-native")
        return

    try:
        opts.install_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        die(f"не удалось создать {opts.install_dir}: {exc.strerror}. Нужны права —\n"
            f"запустите с sudo либо укажите свой каталог: --install-dir")

    step(f"Файлы целей ({opts.install_dir}):")
    for name, text in files:
        path = opts.install_dir / name
        try:
            backup_if_changed(path, text)
            path.write_text(text, encoding="utf-8")
        except OSError as exc:
            die(f"не удалось записать {path}: {exc.strerror}")
        print(f"  {name}: записан")
    print(f"  зданий: {len(BUILDINGS)}, серверная: {len(DATACENTER)} устройств")


# ---------------------------------------------------------------------- агенты
def pid_file(opts):
    return opts.run_dir / "agents.json"


def read_pids(opts):
    path = pid_file(opts)
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return {}
    return {}


def process_state(pid):
    """'работает' | 'заморожен' | None — процесса нет или это не snmpsim."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            if b"snmpsim" not in fh.read():
                return None
        # поле после последней «)» — состояние процесса; имя в comm может
        # содержать скобки и пробелы, поэтому разбор не по счёту полей
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            field = fh.read().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return None
    return "заморожен" if field in ("T", "t") else "работает"


def _ber(tag, payload):
    length = len(payload)
    if length < 0x80:
        size = bytes([length])
    else:
        raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
        size = bytes([0x80 | len(raw)]) + raw
    return bytes([tag]) + size + payload


def snmp_get(oid, community="public", request_id=1):
    """GetRequest (BER) без pysnmp — чтобы проверить агента из системного python."""
    body = bytes([oid[0] * 40 + oid[1]]) + bytes(oid[2:])
    varbind = _ber(0x30, _ber(0x06, body) + _ber(0x05, b""))
    pdu = _ber(0xA0, _ber(0x02, request_id.to_bytes(4, "big")) + _ber(0x02, b"\x00")
               + _ber(0x02, b"\x00") + _ber(0x30, varbind))
    return _ber(0x30, _ber(0x02, b"\x01") + _ber(0x04, community.encode()) + pdu)


def answers(port, timeout=1.0):
    """Отвечает ли агент на порту по SNMP (запрос sysDescr)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(snmp_get((1, 3, 6, 1, 2, 1, 1, 1, 0)), (LISTEN_HOST, port))
            reply = sock.recvfrom(512)[0]
    except OSError:
        return False
    return len(reply) > 0 and reply[0] == 0x30


def port_busy(port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((LISTEN_HOST, port))
    except OSError:
        return True
    return False


def stop_agents(opts):
    """SIGTERM всем агентам из pid-файла. Замороженным перед этим SIGCONT —
    иначе SIGTERM ждёт продолжения процесса. Возвращает число остановленных."""
    stopped = 0
    for name, pid in read_pids(opts).items():
        if process_state(pid) is None:
            continue
        try:
            os.kill(pid, signal.SIGCONT)
            os.kill(pid, signal.SIGTERM)
            for _ in range(50):
                if process_state(pid) is None:
                    break
                time.sleep(0.1)
            if process_state(pid) is not None:
                os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        stopped += 1
        print(f"  {name}: остановлен")
    pid_file(opts).unlink(missing_ok=True)
    return stopped


def agent_id(device):
    """Имя каталогов и файлов агента — порт, а не имя ИБП: snmpsim падает на
    не-ASCII в пути к данным (PyAsn1UnicodeEncodeError), а «Шкаф 01» — как раз
    такое имя. Порт уникален и всегда короткий."""
    return str(device["port"])


def state_path(opts, device):
    # В параметрах записи .snmprec лежит только имя файла: путь к каталогу
    # передаётся агенту через UPS_EMULATOR_STATE_DIR — в самой записи путь
    # пришлось бы писать по-латыни и без запятых.
    return opts.run_dir / "state" / f"{agent_id(device)}.json"


def write_state(opts, device, state):
    path = state_path(opts, device)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def start_agents(opts, responder, metrics, variation):
    if read_pids(opts):
        # прежний запуск: останавливаем, порты нужны заново поднятым агентам
        step("Останавливаю прежних агентов")
        stop_agents(opts)
    busy = [d["port"] for d in all_devices(opts) if port_busy(d["port"])]
    if busy:
        die("UDP-порты заняты чем-то другим: " + ", ".join(map(str, busy))
            + ". Освободите их или задайте --base-port")
    for name in ("data", "cache", "logs", "state"):
        shutil.rmtree(opts.run_dir / name, ignore_errors=True)
        (opts.run_dir / name).mkdir(parents=True, exist_ok=True)

    if not str(opts.run_dir).isascii():
        die(f"в пути {opts.run_dir} есть буквы кроме латиницы — snmpsim не сможет загрузить"
            f" данные. Укажите другой каталог: --run-dir /tmp/ups-emulator")
    env = dict(os.environ, UPS_EMULATOR_STATE_DIR=str(opts.run_dir / "state"))

    step("Данные:")
    for device in all_devices(opts):
        records = build_records(device, metrics, device["scenario"], f"{agent_id(device)}.json")
        data = opts.run_dir / "data" / agent_id(device)
        data.mkdir(parents=True, exist_ok=True)
        (data / "public.snmprec").write_text("\n".join(records) + "\n", encoding="utf-8")
        (opts.run_dir / "cache" / agent_id(device)).mkdir()
        if device["scenario"]:
            write_state(opts, device, initial_state(device, time.time(), variation))
        mode = device.get("state", "mains") if device["scenario"] else "дрейф"
        print(f"  {device['name']}: {len(records)} записей, порт {device['port']}, {mode}")

    step("Агенты:")
    pids = {}
    for device in all_devices(opts):
        cmd = [
            str(responder),
            f"--data-dir={opts.run_dir / 'data' / agent_id(device)}",
            f"--variation-modules-dir={TESTS / 'variation'}",
            f"--cache-dir={opts.run_dir / 'cache' / agent_id(device)}",
            f"--agent-udpv4-endpoint={LISTEN_HOST}:{device['port']}",
            "--log-level=error",
        ]
        try:
            with open(opts.run_dir / "logs" / f"{agent_id(device)}.log", "wb") as log:
                proc = subprocess.Popen(cmd, stdout=log, stderr=log, env=env,
                                        start_new_session=True)
        except OSError as exc:
            die(f"не удалось запустить агента {device['name']}: {exc}")
        pids[device["name"]] = proc.pid
    pid_file(opts).write_text(json.dumps(pids, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # «нет связи» — замороженный агент: порт занят, ответа нет, как у
    # выключенного ИБП. Замораживаем после того, как все поднялись.
    deadline = time.time() + 20
    silent = []
    while time.time() < deadline:
        silent = [d["name"] for d in all_devices(opts) if not answers(d["port"], 0.3)]
        if not silent:
            break
        time.sleep(0.3)
    if silent:
        die("не отвечают: " + ", ".join(silent) + f"\nжурналы: {opts.run_dir / 'logs'}")
    off = [d for d in all_devices(opts) if d.get("state") == "off"]
    for device in off:
        os.kill(pids[device["name"]], signal.SIGSTOP)
    print(f"  запущено агентов: {len(pids)} ({LISTEN_HOST}:{opts.base_port}…)")
    if off:
        print("  не отвечают (нет связи): " + ", ".join(d["name"] for d in off))
    return pids


# -------------------------------------------------------------------- команды
def cmd_up(opts, variation):
    responder = ensure_venv(opts)
    snmp_yml = opts.install_dir / "snmp.yml"
    if not snmp_yml.is_file():
        snmp_yml = REPO / "snmp.yml"
    metrics = parse_snmp_yml(snmp_yml)
    if not metrics:
        die(f"не удалось разобрать {snmp_yml}: нет блока metrics")
    if not opts.no_targets:
        write_targets(opts)
    start_agents(opts, responder, metrics, variation)
    print("\nГотово. Prometheus подхватит цели за ~30 с, данные появятся через 1–2 опроса.")
    print(f"Остановить: {script_name()} down   Состояние: {script_name()} status")
    return 0


def cmd_down(opts, _variation):
    step("Останавливаю агентов")
    print(f"  остановлено: {stop_agents(opts)}")
    print(f"\nФайлы целей не тронуты: виртуальные ИБП теперь показываются как «нет связи».")
    print("Прежние файлы (если были) лежат рядом, с суффиксом .bak-<дата>.")
    return 0


def cmd_status(opts, variation):
    pids = read_pids(opts)
    if not pids:
        print("агенты не запускались")
        return 1
    now = time.time()
    alive = 0
    print(f"{'ИБП':<10} {'порт':>5}  {'агент':<10} {'питание':<8} {'заряд':>5}  остаток")
    for device in all_devices(opts):
        pid = pids.get(device["name"])
        proc = process_state(pid) if pid else None
        alive += proc is not None
        try:
            with open(state_path(opts, device), encoding="utf-8") as fh:
                st = json.load(fh)
        except (OSError, ValueError):
            print(f"{device['name']:<10} {device['port']:>5}  {proc or 'не работает':<10} дрейф")
            continue
        charge = variation.charge_now(st, now)
        runtime = float(st.get("runtime", variation.DEFAULT_RUNTIME))
        proc = proc or "не работает"
        print(f"{device['name']:<10} {device['port']:>5}  {proc:<10} {st.get('state', 'mains'):<8} "
              f"{round(charge):>3} %  {round(charge / 100 * runtime)} мин")
    return 0 if alive == len(pids) else 1


def cmd_targets(opts, _variation):
    write_targets(opts)
    return 0


def apply_state(opts, variation, device, state, now, charge=None):
    """Записывает новое состояние устройства и размораживает агент.
    Возвращает записанное состояние."""
    try:
        with open(state_path(opts, device), encoding="utf-8") as fh:
            old = json.load(fh)
    except (OSError, ValueError):
        old = initial_state(device, now, variation)
    if charge is None:
        charge = variation.charge_now(old, now)
    new = dict(old, state=state, since=now, charge=charge)
    if state == "mains" and old.get("state") == "battery":
        # питание вернулось — счётчик сбоев входа увеличивается
        new["line_bads"] = int(old.get("line_bads", 0)) + 1
    write_state(opts, device, new)
    pid = read_pids(opts).get(device["name"])
    if pid and process_state(pid) == "заморожен":
        os.kill(pid, signal.SIGCONT)
    return new


def cmd_set(opts, variation):
    device = find_device(opts, opts.name)
    if device is None:
        die(f"нет ИБП с именем «{opts.name}». Есть: "
            + ", ".join(d["name"] for d in all_devices(opts)))
    if not device["scenario"]:
        die("переключать можно только ИБП серверной: значения ИБП зданий блуждают случайно")
    pid = read_pids(opts).get(device["name"])
    if pid is None or process_state(pid) is None:
        die(f"агент {device['name']} не запущен — сначала: {script_name()} up")
    if opts.state == "off":
        os.kill(pid, signal.SIGSTOP)
        print(f"{device['name']}: не отвечает — на дашборде «нет связи». Вернуть: "
              f"set {device['name']} on")
        return 0
    if opts.state == "on":
        if process_state(pid) == "заморожен":
            os.kill(pid, signal.SIGCONT)
        print(f"{device['name']}: снова отвечает")
        return 0
    if opts.charge is not None and not 0 < opts.charge <= 100:
        die("--charge — проценты от 1 до 100")

    now = time.time()
    st = apply_state(opts, variation, device, opts.state, now, opts.charge)
    if opts.state == "battery" and st["charge"] <= 0:
        print(f"{device['name']}: батарея была разряжена — начинаю со 100 %")
        st = apply_state(opts, variation, device, "battery", now, 100)
    charge = round(st["charge"])
    if opts.state == "battery":
        left = round(st["charge"] / 100 * float(st["runtime"]))
        print(f"{device['name']}: от батареи, заряд {charge} %, до разряда ~{left} мин")
    elif opts.state == "bypass":
        print(f"{device['name']}: на байпасе, заряд {charge} %")
    else:
        print(f"{device['name']}: от сети, заряд {charge} %" + (" (заряжается)" if charge < 100 else ""))
    print("Дашборд покажет это через 1–2 опроса (около минуты).")
    return 0


def cmd_demo(opts, variation):
    changed = 0
    now = time.time()
    pids = read_pids(opts)
    for device in all_devices(opts):
        if not device["scenario"]:
            continue
        pid = pids.get(device["name"])
        if pid is None or process_state(pid) is None:
            die(f"агент {device['name']} не запущен — сначала: {script_name()} up")
        write_state(opts, device, initial_state(device, now, variation))
        if process_state(pid) == "заморожен":
            os.kill(pid, signal.SIGCONT)
        if device.get("state") == "off":
            os.kill(pid, signal.SIGSTOP)
        changed += 1
    print(f"Стартовый сценарий восстановлен для {changed} ИБП серверной.")
    print("Дашборд покажет это через 1–2 опроса (около минуты).")
    return 0


def main():
    ap = argparse.ArgumentParser(
        description="Виртуальные ИБП: демо-стенд и проверка дашбордов",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("command", choices=["up", "down", "status", "targets", "set", "demo"])
    ap.add_argument("name", nargs="?", help="имя ИБП (для set)")
    ap.add_argument("state", nargs="?", choices=["mains", "battery", "bypass", "off", "on"],
                    help="состояние (для set)")
    ap.add_argument("--charge", type=int, default=None,
                    help="заряд в процентах на момент переключения (для set)")
    ap.add_argument("--install-dir", default=str(REPO),
                    help="каталог стека: куда писать targets.yml и targets-dc.json и откуда "
                         "брать snmp.yml (по умолчанию — корень репозитория; файлы целей в него "
                         "пишутся, только если там есть .env)")
    ap.add_argument("--venv", default=str(TESTS / ".venv"),
                    help="виртуальное окружение со snmpsim (создаётся при первом запуске)")
    ap.add_argument("--run-dir", default=str(TESTS / ".run"),
                    help="каталог данных агентов: записи, состояние, журналы")
    ap.add_argument("--base-port", type=int, default=DEFAULT_BASE_PORT,
                    help=f"первый UDP-порт агентов (по умолчанию {DEFAULT_BASE_PORT})")
    ap.add_argument("--no-targets", action="store_true",
                    help="не переписывать файлы целей в каталоге стека")
    opts = ap.parse_args()
    opts.install_dir_given = "--install-dir" in sys.argv
    if opts.command == "set":
        if not opts.name or not opts.state:
            ap.error("для set нужны имя ИБП и состояние: set Шкаф 08 battery")
    else:
        opts.name = opts.state = opts.charge = None
    opts.install_dir, opts.venv, opts.run_dir = (
        Path(p).expanduser().resolve() for p in (opts.install_dir, opts.venv, opts.run_dir))
    try:
        opts.run_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        die(f"нет доступа к {opts.run_dir}: {exc.strerror}")

    variation = load_variation()
    handler = {"up": cmd_up, "down": cmd_down, "status": cmd_status, "targets": cmd_targets,
               "set": cmd_set, "demo": cmd_demo}[opts.command]
    return handler(opts, variation)


if __name__ == "__main__":
    sys.exit(main())
