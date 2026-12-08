#!/usr/bin/env python3
"""Проверка списка ИБП серверной (targets-dc.json) — то, чего не видит `jq`.

Файл читает сам Prometheus (file_sd): опечатка в JSON — и весь список молча
игнорируется, на дашборде «ИБП — серверная» не остаётся ни одного устройства.
Проверяет:

  1. JSON — массив групп; в каждой «targets» (список адресов) и необязательные
     «labels» (строки);
  2. адрес — IP или имя хоста, с необязательным портом;
  3. «ups_name» есть и уникален — по нему дашборд и история отличают ИБП;
  4. «site» есть: дашборд «ИБП — серверная» показывает только свою площадку,
     ИБП без site на нём не появится (в общем обзоре — появится);
  5. «site» совпадает с площадкой дашборда (переменная dc_site в
     grafana/dashboards/ups-dc.json) — иначе ИБП так же выпадает из вида;
  6. «snmp_module» (если задан) есть среди модулей snmp.yml — с неизвестным
     именем snmp_exporter ответит ошибкой и ИБП будет недоступен.

Предупреждения (не влияют на код возврата):

  6. для экрана «ИБП — стойки ЦОД» стойка попадает на плитку только через
     слот — константу slot_NN с названием стойки (метка location) в
     grafana/dashboards/ups-racks.json; ИБП своей площадки без подходящего
     слота или без location показывается только на «ИБП — серверной».

Запуск: python3 tools/check-targets.py [файл]  (по умолчанию — targets-dc.json
в каталоге репозитория). Ненулевой код возврата — есть проблемы.
Зависимостей нет.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
DASHBOARD = REPO / "grafana" / "dashboards" / "ups-dc.json"
DASHBOARD_VAR = "dc_site"
RACKS_DASHBOARD = REPO / "grafana" / "dashboards" / "ups-racks.json"
SNMP_YML = REPO / "snmp.yml"
# host (IPv4, IPv6 в скобках или имя) с необязательным портом
ADDRESS_RE = re.compile(r"^(?:[0-9A-Za-z](?:[0-9A-Za-z.-]*[0-9A-Za-z])?|\[[0-9A-Fa-f:]+\])"
                        r"(?::([0-9]{1,5}))?$")


def dashboard_site() -> str | None:
    """Площадка дашборда «ИБП — серверная»: значение константы dc_site.

    None — дашборда рядом нет (файл проверяют вне установки): тогда
    соответствие площадке не проверяется.
    """
    try:
        dash = json.loads(DASHBOARD.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    for var in (dash.get("templating") or {}).get("list") or []:
        if var.get("name") == DASHBOARD_VAR:
            # у константы значение лежит в query — это исторический формат Grafana
            return str(var.get("query") or "")
    return None


def racks_slots() -> tuple:
    """Слоты экрана «ИБП — стойки ЦОД»: (площадка racks_site, значения
    непустых констант slot_NN). Дашборда рядом нет — (None, []).
    """
    try:
        dash = json.loads(RACKS_DASHBOARD.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, []
    variables = (dash.get("templating") or {}).get("list") or []
    site = next((str(v.get("query") or "") for v in variables if v.get("name") == "racks_site"), None)
    slots = [str(v.get("query")) for v in variables
             if re.fullmatch(r"slot_\d\d", str(v.get("name"))) and str(v.get("query") or "").strip()]
    return site, slots


def has_slot(slots: list, location: str) -> bool:
    """Есть ли слот с таким названием — подбор как в дашборде: ^название$."""
    for value in slots:
        try:
            if re.fullmatch(value, location):
                return True
        except re.error:
            continue
    return False


def check(data, site_pattern: str | None) -> list:
    errors: list = []
    if not isinstance(data, list):
        return ["файл — не массив, ожидается [ {\"targets\": [...], \"labels\": {...}}, ... ]"]

    seen: dict = {}
    for idx, group in enumerate(data, start=1):
        place = f"запись {idx}"
        if not isinstance(group, dict):
            errors.append(f"{place}: не объект (ожидалось {{\"targets\": …, \"labels\": …}})")
            continue

        targets = group.get("targets")
        if not isinstance(targets, list) or not targets:
            errors.append(f"{place}: нет непустого списка «targets»")
            targets = []
        for target in targets:
            match = ADDRESS_RE.match(target) if isinstance(target, str) else None
            if match is None:
                errors.append(f"{place}: адрес {target!r} не похож на IP или имя хоста[:порт]")
            elif match.group(1) is not None and not 0 < int(match.group(1)) < 65536:
                errors.append(f"{place}: порт в адресе {target!r} вне диапазона 1–65535")

        labels = group.get("labels", {})
        if not isinstance(labels, dict):
            errors.append(f"{place}: «labels» — не объект со строками")
            continue
        for key, value in labels.items():
            if not isinstance(value, str):
                errors.append(f"{place}: метка {key!r} — не строка")
            elif key in ("site", "ups_name") and not value.strip():
                errors.append(f"{place}: метка {key!r} пустая")

        name = labels.get("ups_name")
        if not isinstance(name, str) or not name.strip():
            errors.append(f"{place}: нет метки «ups_name» — по ней дашборд и история"
                          f" отличают ИБП друг от друга")
        elif name in seen:
            errors.append(f"{place}: ups_name {name!r} повторяется (запись {seen[name]})"
                          f" — два ИБП склеятся в один")
        else:
            seen[name] = idx
            if len(targets) > 1:
                errors.append(f"{place}: у одного ups_name {name!r} несколько адресов —"
                              f" имя должно быть уникально у каждого ИБП, разделите запись")

        site = labels.get("site")
        if isinstance(site, str) and site.strip():
            if site_pattern is not None and not re.fullmatch(site_pattern, site):
                errors.append(
                    f"{place}: site={site!r}, а дашборд «ИБП — серверная» показывает"
                    f" площадку {site_pattern!r} — ИБП {name!r} на нём не появится")
        else:
            errors.append(f"{place}: нет метки «site» — ИБП {name!r} не попадёт на дашборд"
                          f" «ИБП — серверная» (в общем обзоре будет виден)")
    return errors


def check_racks(data, racks: tuple) -> list:
    """Предупреждения для экрана стоек: ИБП площадки стоек без слота."""
    racks_site, slots = racks
    warnings: list = []
    if racks_site is None:
        return warnings
    for idx, group in enumerate(data, start=1):
        if not isinstance(group, dict):
            continue
        labels = group.get("labels") if isinstance(group.get("labels"), dict) else {}
        site, location = labels.get("site"), labels.get("location")
        try:
            on_racks_site = isinstance(site, str) and re.fullmatch(racks_site, site)
        except re.error:
            break  # площадка стоек — битый regex, дашборд сам покажет ошибку запроса
        if not on_racks_site:
            continue
        if not isinstance(location, str) or not location.strip():
            warnings.append(f"запись {idx}: нет метки «location» — на «ИБП — стойки ЦОД» негде "
                            f"взять название стойки, ИБП {labels.get('ups_name')!r} будет только "
                            f"на «ИБП — серверной»")
        elif not has_slot(slots, location):
            warnings.append(f"запись {idx}: нет слота с названием {location!r} "
                            f"(константы slot_NN в grafana/dashboards/ups-racks.json) — на «ИБП — "
                            f"стойки ЦОД» ИБП {labels.get('ups_name')!r} не попадёт, только на "
                            f"«ИБП — серверной»")
    return warnings


def snmp_modules() -> set | None:
    """Имена модулей из snmp.yml — простым разбором текста, без PyYAML.

    None — snmp.yml рядом нет (файл проверяют вне установки).
    """
    try:
        lines = SNMP_YML.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    modules: set = set()
    in_modules = False
    for line in lines:
        if line.startswith("modules:"):
            in_modules = True
            continue
        if not in_modules:
            continue
        if line and not line.startswith(" "):
            break
        match = re.match(r"^  (\w+):\s*$", line)
        if match:
            modules.add(match.group(1))
    return modules


def check_modules(data, modules: set | None) -> list:
    """Ошибки для snmp_module, которого нет в snmp.yml: ИБП будет недоступен."""
    errors: list = []
    if modules is None:
        return errors
    known = ", ".join(sorted(modules)) or "нет ни одного"
    for idx, group in enumerate(data, start=1):
        if not isinstance(group, dict):
            continue
        labels = group.get("labels") if isinstance(group.get("labels"), dict) else {}
        module = labels.get("snmp_module")
        if isinstance(module, str) and module and module not in modules:
            errors.append(f"запись {idx}: snmp_module {module!r} нет в snmp.yml "
                          f"(есть: {known}) — snmp_exporter ответит ошибкой, "
                          f"ИБП {labels.get('ups_name')!r} будет недоступен")
    return errors


def main() -> int:
    ap = argparse.ArgumentParser(description="Проверка списка ИБП серверной targets-dc.json")
    ap.add_argument("file", nargs="?", default=str(REPO / "targets-dc.json"),
                    help="проверяемый файл (по умолчанию targets-dc.json в каталоге репозитория)")
    args = ap.parse_args()
    path = Path(args.file)

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"не удалось прочитать {path}: {exc.strerror}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Проверка {path.name}: некорректный JSON — Prometheus проигнорирует файл целиком\n",
              file=sys.stderr)
        print(f"  * {exc}", file=sys.stderr)
        return 1

    site = dashboard_site()
    racks = racks_slots()
    errors = check(data, site) + check_modules(data, snmp_modules())
    warnings = check_racks(data, racks) if isinstance(data, list) else []
    for msg in warnings:
        print(f"предупреждение: {msg}", file=sys.stderr)
    if errors:
        print(f"Проверка {path.name}: проблем — {len(errors)}\n", file=sys.stderr)
        for msg in errors:
            print(f"  * {msg}", file=sys.stderr)
        return 1
    print(f"{path.name}: OK, устройств — {len(data)}"
          + (f", все на площадке {site!r}" if site is not None else "")
          + (f", без слота на «стойках» — {len(warnings)}" if warnings else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
