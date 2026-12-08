#!/usr/bin/env python3
"""Семантические проверки дашбордов Grafana — то, чего не видит `jq -e`.

Проверяет по каждому файлу `grafana/dashboards/*.json`:

  1. уникальность `panel id` (дубли появляются при копировании панелей и ломают
     ссылки «?panelId=…» и вкладки в URL);
  2. раскладку `gridPos`: панель влезает в сетку (x + w <= 24) и соседние панели
     одного ряда не перекрываются (после удаления панели легко оставить дырку
     или наложение — в браузере это видно только глазами);
  3. все панели, кроме `row`/`alertlist`, ходят в разрешённые источники данных
     (по умолчанию `prometheus`) — ловит «случайную» панель с `-- Grafana --`
     и Random Walk;
  4. внутренние ссылки `/d/<uid>/…` указывают на существующий дашборд;
  5. монитор — первый экран обзора в отдельном дашборде: 8 счётчиков,
     «Требует внимания» с фиксированным размером текста, «Активные алерты»,
     «Последний опрос ИБП», «Парк» и ссылка обратно на обзор;
  6. серверная — плитка на каждый ИБП и ограничение по площадке в каждом
     селекторе: пропуск = на настенный экран серверной попадут ИБП зданий;
  7. совмещённый «серверная + объекты» — счётчики в две строки (ЦОД и площадки),
     колонки плиток с вертикальным повтором и своими переменными (первая колонка
     — «впадина» для всего, что не забрали остальные) и один из двух матчеров
     площадки в каждом селекторе;
  8. во всех дашбордах — панель с повтором фильтруется точным совпадением
     (`instance="$переменная"`), цвет шага порога — строка, а остаток до
     разряда исключает ноль минут на сети (карты Net Agent его не оценивают).

Правила 6–8 покрыты тестами — `tests/test_check_dashboard.py`.

Дополнительно, если рядом лежит `grafana-groups.py`, для каждого дашборда
собираются копии группы (`make_group_dashboard`) в двух вариантах доступа —
ручной regex по `location` и список площадок (`site`) — и проверяются отдельно:
копии живут в своей организации, поэтому **все** ссылки в них должны вести на
копии этой организации, а не на базовые дашборды из Main Org, а фильтр доступа
обязан попасть в каждое выражение с `job="snmp"` (пропущенное выражение =
панель, показывающая чужую территорию).

Запуск: `python3 tools/check-dashboard.py` (из любого каталога — путь к репозиторию
берётся от расположения скрипта). Ненулевой код возврата — есть проблемы.
Зависимостей нет, годится и для CI, и для локальной проверки перед коммитом.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GRID_MAX_WIDTH = 24                      # ширина сетки Grafana в клетках
DEFAULT_DATASOURCES = ("prometheus",)    # uid источников, допустимых в дашбордах
# Панели без запросов к источнику данных: список алертов читает правила самой
# Grafana. У них нет datasource и targets — проверка источника к ним не относится.
NO_QUERY_PANELS = ("row", "alertlist", "text")
LINK_RE = re.compile(r"/d/([A-Za-z0-9\-_]+)")


def load(path: Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def collect_ids(panels, ids: dict, errors: list, name: str, place: str = "") -> None:
    """Собирает panel id по всему дашборду: они общие для всех уровней."""
    for idx, panel in enumerate(panels):
        here = f"{place}[{idx}]" if place else f"[{idx}]"
        pid = panel.get("id")
        if pid is not None:
            if pid in ids:
                errors.append(f"{name}: panel id {pid} повторяется ({ids[pid]} и {here})")
            else:
                ids[pid] = here
        collect_ids(panel.get("panels") or [], ids, errors, name, here)


def check_container(name: str, panels: list, errors: list, place: str = "") -> int:
    """Проверяет один контейнер панелей: источник данных, границы, перекрытия.

    Перекрытия ищем только среди соседей (вложенные панели строк имеют свою
    систему координат, поэтому с панелями других строк их сравнивать нельзя).
    """
    count = 0
    for idx, panel in enumerate(panels):
        count += 1
        title = panel.get("title") or panel.get("type") or "?"
        here = f"{place}[{idx}]" if place else f"[{idx}]"

        if panel.get("type") not in NO_QUERY_PANELS or panel.get("targets"):
            ds = panel.get("datasource")
            uid = ds.get("uid") if isinstance(ds, dict) else ds
            if uid not in DEFAULT_DATASOURCES:
                errors.append(
                    f"{name}: панель «{title}» ({here}) с источником {uid!r} — "
                    f"ожидается один из {list(DEFAULT_DATASOURCES)}"
                )

        grid = panel.get("gridPos") or {}
        x, w, y = grid.get("x", 0), grid.get("w", 0), grid.get("y")
        if grid:
            if x < 0 or w <= 0 or x + w > GRID_MAX_WIDTH:
                errors.append(
                    f"{name}: панель «{title}» ({here}) не влезает в сетку: "
                    f"x={x}, w={w} (предел {GRID_MAX_WIDTH})"
                )
            else:
                for other in panels[idx + 1:]:
                    ogrid = other.get("gridPos") or {}
                    if ogrid.get("y") != y:
                        continue
                    ox, ow = ogrid.get("x", 0), ogrid.get("w", 0)
                    if x < ox + ow and ox < x + w:
                        errors.append(
                            f"{name}: панели «{title}» и «{other.get('title')}» "
                            f"перекрываются в ряду y={y}: x={x} w={w} против x={ox} w={ow}"
                        )

        nested = panel.get("panels")
        if nested:
            count += check_container(name, nested, errors, here)
    return count


def iter_strings(obj):
    """Все строки JSON — по ним ищем ссылки внутри дашборда."""
    if isinstance(obj, dict):
        for val in obj.values():
            yield from iter_strings(val)
    elif isinstance(obj, list):
        for val in obj:
            yield from iter_strings(val)
    elif isinstance(obj, str):
        yield obj


def iter_panels(panels):
    """Панели на всех уровнях — в том числе вложенные в строки."""
    for panel in panels:
        yield panel
        yield from iter_panels(panel.get("panels") or [])


def _repeat_filter_errors(name: str, var: str, panels, errors: list) -> None:
    for panel in panels:
        title = panel.get("title") or panel.get("type") or "?"
        broken = [text for text in (t.get("expr") or "" for t in panel.get("targets") or [])
                  if f'=~"${var}"' in text or (
                      text.count('job="snmp"') and f'="${var}"' not in text)]
        if broken:
            errors.append(
                f"{name}: панель «{title}» с повтором по {var} фильтруется не точным "
                f'совпадением — нужно =\"${var}\" '
                f"({len(broken)} выраж., первое: {' '.join(broken[0].split())[:60]})")


def check_repeats(name: str, dash: dict, errors: list) -> None:
    """Панель с повтором фильтруется только точным совпадением с переменной.

    В каждую копию панели Grafana подставляет одно значение переменной повтора.
    В селекторе `=~"…"` оно попадает в регулярное выражение как есть, без
    экранирования: имя «Шкаф 2 (осн)» превращается в шаблон «Шкаф 2 осн», не
    совпадает само с собой — и плитка остаётся без данных.

    К панелям внутри повторяющейся строки это не относится: там Grafana
    форматирует мультивыбор как регулярное выражение, и точное `=` ломает
    запрос при выборе нескольких ИБП — панели остаются без данных.
    """
    for panel in iter_panels(dash.get("panels") or []):
        var = panel.get("repeat")
        if not var or panel.get("type") == "row":
            continue
        _repeat_filter_errors(name, var, [panel], errors)


# Переменная повтора спрашивает Prometheus «кто опрашивается сейчас».
# `label_values` смотрит на весь период экрана: ИБП, убранный из targets или
# переименованный, ещё до 6 часов остаётся в списке — и его плитка стоит
# «Field not found» (данных-то уже нет). `query_result` берёт текущие серии.
REPEAT_QUERY_PREFIX = "query_result("


def check_repeat_variables(name: str, dash: dict, errors: list) -> None:
    """Переменные повтора перечисляют только текущие ИБП, без «призраков»."""
    variables = {v.get("name"): v for v in (dash.get("templating") or {}).get("list") or []}
    for panel in iter_panels(dash.get("panels") or []):
        var = panel.get("repeat")
        variable = variables.get(var) if var else None
        if variable is None:
            continue  # отсутствие переменной отмечают другие проверки
        query = variable.get("query") or ""
        if not query.startswith(REPEAT_QUERY_PREFIX):
            errors.append(
                f"{name}: переменная {var} перечисляет ИБП за весь период экрана — "
                f"убранный или переименованный ИБП до 6 часов стоит плиткой "
                f"«Field not found»; нужен запрос вида query_result(up{{…}}): "
                f"{' '.join(query.split())[:70]}")


def _array_threshold_colors(node):
    """Цвета шагов порогов, записанные не строкой, — на любой глубине."""
    if isinstance(node, dict):
        if "mode" in node and isinstance(node.get("steps"), list):
            for step in node["steps"]:
                if isinstance(step, dict) and not isinstance(step.get("color"), str):
                    yield step.get("color")
        for value in node.values():
            yield from _array_threshold_colors(value)
    elif isinstance(node, list):
        for value in node:
            yield from _array_threshold_colors(value)


def check_threshold_colors(name: str, dash: dict, errors: list) -> None:
    """Цвет шага порога — строка: Grafana 11 падает на массиве в этом поле."""
    for panel in iter_panels(dash.get("panels") or []):
        bad = next(_array_threshold_colors([panel.get("fieldConfig"), panel.get("options")]), None)
        if bad is not None:
            # у счётчиков без заголовка имя подсказывает легенда строк («{{zone}} · в сети»)
            legend = next((t.get("legendFormat") for t in panel.get("targets") or [] if t.get("legendFormat")), None)
            title = panel.get("title") or legend or panel.get("type") or "?"
            errors.append(
                f"{name}: панель «{title}»: цвет порога записан как {bad!r}, "
                f"а нужна строка — Grafana роняет такую панель "
                f"(TypeError: …toLowerCase is not a function)")


# Остаток до разряда. Карты типа Net Agent оценивают остаток только на батарее,
# а на сети отдают 0 минут. Ноль на сети — не «осталось 0 минут», а «не
# измеряется»: без исключения плитка краснеет на исправном ИБП, а «Мин.
# остаток» показывает 0. На батарее ноль остаётся нулём — это уже авария.
RUNTIME_METRIC = "upsEstimatedMinutesRemaining"
# Селектор без сравнения рядом: именно такое вхождение и задаёт показанное число.
RUNTIME_SELECTOR_RE = re.compile(
    rf"{RUNTIME_METRIC}\{{[^}}]*\}}(?!\s*(?:<|>|==|!=|<=|>=))")
RUNTIME_EXCLUSION_RE = re.compile(
    r"unless on \(instance(?:, location)?\) \(" + RUNTIME_METRIC + r"\{")
RUNTIME_COLOR_RE = re.compile(
    rf"{RUNTIME_METRIC}\{{[^}}]*\}} == 0 unless on \(instance(?:, location)?\) \(upsOutputSource\{{")
# Запросы плитки опознаются по метке кадра — legendFormat у них нет.
RUNTIME_TILE_FRAME = '"m", "'


def _tile_frame(expr: str):
    """Имя кадра запроса плитки («Остаток», «Остаток цвет»…) или None."""
    start = expr.find(RUNTIME_TILE_FRAME)
    if start < 0:
        return None
    return expr[start + len(RUNTIME_TILE_FRAME):].split('"', 1)[0]


def check_runtime(name: str, dash: dict, errors: list) -> None:
    """Остаток до разряда не считает ноль минут на сети ни числом, ни цветом."""
    for panel in iter_panels(dash.get("panels") or []):
        for target in panel.get("targets") or []:
            expr = target.get("expr") or ""
            frame = _tile_frame(expr)
            title = panel.get("title") or panel.get("type") or "?"
            where = f"{name}: панель «{title}»" + (f", запрос «{frame}»" if frame else "")
            shown = " ".join(expr.split())[:60]
            if RUNTIME_SELECTOR_RE.search(expr) and not RUNTIME_EXCLUSION_RE.search(expr):
                errors.append(
                    f"{where}: остаток до разряда не исключает ноль на сети — карта "
                    f"Net Agent на сети отдаёт 0 минут, и плитка покажет красный ноль "
                    f"на исправном ИБП: {shown}")
            if frame == "Остаток цвет" and not RUNTIME_COLOR_RE.search(expr):
                errors.append(
                    f"{where}: ноль минут на сети красит плитку — карта Net Agent на "
                    f"сети отдаёт 0 минут; нужен отдельный шаг для «ноль не на батарее»: "
                    f"{shown}")


def count_marker(dash: dict, needle: str) -> int:
    return sum(text.count(needle) for text in iter_strings(dash))


def check_links(name: str, dash: dict, allowed: set, errors: list) -> int:
    """Каждая ссылка /d/<uid>/… должна указывать на дашборд из этого же места."""
    seen = 0
    for text in iter_strings(dash):
        for uid in LINK_RE.findall(text):
            seen += 1
            if uid not in allowed:
                errors.append(
                    f"{name}: ссылка ведёт на /d/{uid}/, а такого дашборда рядом "
                    f"нет (есть: {', '.join(sorted(allowed)) or '—'})"
                )
    return seen


def load_groups_module():
    path = REPO / "tools" / "grafana-groups.py"
    if not path.is_file():
        print(f"проверка копий групп пропущена: нет {path}", file=sys.stderr)
        return None
    spec = importlib.util.spec_from_file_location("grafana_groups", path)
    if spec is None or spec.loader is None:
        print(f"не удалось загрузить {path}", file=sys.stderr)
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Варианты доступа группы: ручной regex по location (как было) и список
# площадок (site). Второй проверяет, что фильтр доезжает до ВСЕХ выражений —
# именно на нём держится разграничение прав между подразделениями.
GROUP_VARIANTS = (
    ("regex", "selfcheck-loc", ".*", None),
    # Название площадки со спецсимволами RE2: проверяем, что экранирование
    # даёт валидный PromQL, а не только простые названия.
    ("sites", "selfcheck-site", None, ["Площадка №1", "ЦОД-1 (основной)"]),
)


def check_one_copy(module, name: str, dash: dict, slug: str, regex, sites,
                   uid_map: dict, errors: list) -> tuple:
    """Собирает одну копию группы и проверяет её как отдельный дашборд."""
    base_uid = dash.get("uid")
    expected_uid = module.group_dashboard_uid(base_uid, slug)
    result = module.make_group_dashboard(
        dash, slug, f"{dash.get('title')} ({slug})", regex, sites=sites,
        uid=expected_uid, uid_map=uid_map)
    # Старые версии скрипта возвращали (дашборд, число замен) без ссылок.
    copy, replaced = result[0], result[1]
    links = result[2] if len(result) > 2 else None
    copy_name = f"{name} (копия {expected_uid})"

    if copy.get("uid") != expected_uid:
        errors.append(f"{copy_name}: uid копии {copy.get('uid')!r} вместо {expected_uid!r}")

    # Провижининг сам назначает id и папку. Если в JSON остался числовой id
    # (например, из экспорта дашборда), Grafana пытается обновить
    # несуществующий дашборд и падает с «Dashboard not found» — обзор
    # группы так и не появляется, хотя файл на месте.
    for key in ("id", "folderId", "folderUid"):
        if key in copy:
            errors.append(
                f"{copy_name}: в копии остался ключ {key!r} — провижининг "
                f"Grafana может ответить «Dashboard not found»"
            )

    # В организации группы нет ни одного базового дашборда: после копирования
    # не должно остаться ссылок ни на обзор, ни на монитор из Main Org.
    # Сравниваем uid целиком: `/d/ups-monitor/...` — префикс для
    # `/d/ups-monitor-selfcheck/...`, простой count() дал бы ложную ошибку.
    for old_uid in uid_map:
        pattern = re.compile(rf"/d/{re.escape(old_uid)}(?:[/?]|$)")
        left = sum(len(pattern.findall(text)) for text in iter_strings(copy))
        if left:
            errors.append(
                f"{copy_name}: осталась ссылка на базовый дашборд /d/{old_uid}/ — "
                f"в организации группы существуют только копии"
            )

    expected = count_marker(dash, 'job="snmp"')
    if expected and not replaced:
        errors.append(
            f"{copy_name}: фильтр доступа не подставился ни в одно из "
            f"{expected} выражений с job=\"snmp\""
        )

    # Фильтр по площадкам обязан попасть в каждое выражение: пропущенное
    # выражение = панель, которая покажет чужую территорию.
    if sites:
        matcher = module.sites_matcher(sites)
        got = count_marker(copy, f'site=~"{matcher}"')
        if got < expected:
            errors.append(
                f"{copy_name}: фильтр площадок попал только в {got} из {expected} "
                f"выражений — часть панелей покажет чужие территории"
            )

    check_container(copy_name, copy.get("panels") or [], errors)
    # Копии одной организации ссылаются друг на друга (обзор <-> монитор),
    # поэтому разрешены все uid копий, а не только uid этой панели.
    check_links(copy_name, copy, set(uid_map.values()), errors)
    return copy_name, links


def check_group_copies(module, dashes: dict, errors: list) -> int:
    """Собирает копии для фиктивной группы и проверяет их как отдельные дашборды."""
    checked = 0
    for name, dash in dashes.items():
        for label, slug, regex, sites in GROUP_VARIANTS:
            # Карта uid строится по всем дашбордам сразу: копия монитора
            # должна ссылаться на копию обзора этой же группы.
            uid_map = {
                d["uid"]: module.group_dashboard_uid(d["uid"], slug)
                for d in dashes.values() if d.get("uid")
            }
            copy_name, links = check_one_copy(
                module, name, dash, slug, regex, sites, uid_map, errors)
            checked += 1
            if links is not None:
                print(f"  {copy_name} [{label}]: ссылок переадресовано на копии — {links}")

    # Группа без монитора: обзор не должен ссылаться на монитор из Main Org.
    monitor = dashes.get("ups-monitor.json")
    overview = dashes.get("ups-overview.json")
    if monitor and overview:
        slug = "selfcheck-nomon"
        uid_map = {
            overview["uid"]: module.group_dashboard_uid(overview["uid"], slug)}
        copy = module.make_group_dashboard(
            overview, slug, "Обзор без монитора", None,
            sites=["Площадка №1"], uid_map=uid_map)[0]
        module.drop_dashboard_links(copy, monitor["uid"])
        left = sum(len(re.findall(rf"/d/{re.escape(monitor['uid'])}[/?]",
                                  text)) for text in iter_strings(copy))
        if left:
            errors.append(
                "ups-overview.json (копия без монитора): осталась ссылка на "
                "монитор из Main Org — группе она недоступна")
        checked += 1
    return checked


# Совмещённый экран «серверная + объекты»: слева колонки плиток ИБП площадки
# dc_site, справа — колонка всех остальных. Панель с горизонтальным повтором
# всегда занимает всю ширину сетки (в v1.10.0 из-за этого правая колонка
# уезжала вниз), поэтому каждая колонка — отдельная панель canvas с
# вертикальным повтором и своей переменной. Отсюда два правила:
#   * колонка повторяется по вертикали и фильтруется своей переменной — иначе
#     она покажет весь ЦОД или вытеснит соседние колонки;
#   * первая колонка — «впадина» для всего, что не забрали остальные: ИБП с
#     неподходящим рядом иначе не попадёт ни в одну колонку и пропадёт с экрана.
# Дисциплина зоны та же, что у серверной, но матчеров два: каждый селектор
# обязан быть отнесён либо к серверной (site=~"$dc_site"), либо к остальным
# объектам (site!~"$dc_site") — селектор без матчера не отнесён никуда, и
# фильтр группы в него не доедет.
COMBINED_UID = "ups-combined"
COMBINED_IN = 'site=~"$dc_site"'
COMBINED_OUT = 'site!~"$dc_site"'
DC_COLUMNS = ("dc_col1", "dc_col2", "dc_col3")
SITES_COLUMN = "instance_rest"
# У счётчиков нет заголовка (вторую строку занял бы он): строки различает
# легенда «{{zone}} · <слово>», по ней счётчик и опознаётся.
COUNTER_WORDS = ("в сети", "нет связи", "от батареи")
COUNTER_ROW_LEGEND = "{{zone}} · "


def check_combined(name: str, dash: dict, errors: list) -> None:
    """Совмещённый: счётчики в две строки, вертикальные колонки, матчеры в селекторах."""
    if dash.get("uid") != COMBINED_UID:
        return

    panels = dash.get("panels") or []
    variables = (dash.get("templating") or {}).get("list") or []
    if not any(v.get("name") == DC_VAR and v.get("type") == "constant" for v in variables):
        errors.append(f"{name}: нет константы {DC_VAR} — неясно, какая площадка «серверная»")

    for var in DC_COLUMNS + (SITES_COLUMN,):
        zone = COMBINED_IN if var in DC_COLUMNS else COMBINED_OUT
        tiles = [p for p in panels if p.get("repeat") == var]
        if len(tiles) != 1 or tiles[0].get("type") != "canvas" or tiles[0].get("repeatDirection") != "v":
            errors.append(
                f"{name}: нет колонки {var} (canvas, repeat: {var}, repeatDirection: v) — "
                f"«один ИБП = одна плитка»; колонка с горизонтальным повтором "
                f"займёт всю ширину, и остальные уедут вниз")
        else:
            # точное совпадение с переменной повтора проверяет check_repeats
            for text in (t.get("expr") or "" for t in tiles[0].get("targets") or []):
                selectors = text.count('job="snmp"')
                if selectors and selectors != text.count(zone):
                    errors.append(
                        f"{name}: колонка {var} не отнесена к своей зоне ({zone}): {text[:70]}")

        variable = next((v for v in variables if v.get("name") == var), None)
        if variable is None:
            errors.append(f"{name}: нет переменной {var} — колонка не знает, какие ИБП показывать")
            continue
        if variable.get("multi") is not True or variable.get("includeAll") is not True:
            errors.append(
                f"{name}: переменная {var} должна быть multi и includeAll — "
                f"иначе повтор даст одну плитку вместо колонки")
        query = variable.get("query") or ""
        if zone not in query:
            errors.append(f"{name}: переменная {var} выбирает ИБП вне своей зоны ({zone}): {query[:70]}")
        if var == DC_COLUMNS[0]:
            if "location!~" not in query:
                errors.append(
                    f"{name}: первая колонка {var} — «впадина»: в её запросе нужен "
                    f'матчер location!~"…", иначе ИБП мимо остальных колонок пропадёт с экрана')

    for word in COUNTER_WORDS:
        counters = [p for p in panels if p.get("type") == "stat" and any(
            (t.get("legendFormat") or "") == COUNTER_ROW_LEGEND + word for t in p.get("targets") or [])]
        if len(counters) != 1:
            errors.append(
                f"{name}: нет счётчика «{word}» в две строки (stat, legendFormat "
                f"«{COUNTER_ROW_LEGEND}{word}»)")
            continue
        expr = " ".join(t.get("expr") or "" for t in counters[0].get("targets") or [])
        missing = [row for row, zone in (("ЦОД", COMBINED_IN), ("Площадки", COMBINED_OUT))
                   if zone not in expr]
        if missing:
            errors.append(
                f"{name}: счётчик «{word}» считает не обе строки: нет "
                f"{', '.join(f'строки «{row}»' for row in missing)} — нужны селекторы "
                f"серверной ({COMBINED_IN}) и площадок ({COMBINED_OUT})")

    for text in iter_strings(dash):
        selectors = text.count('job="snmp"')
        if selectors and text.count(COMBINED_IN) + text.count(COMBINED_OUT) < selectors:
            errors.append(
                f"{name}: селектор без {COMBINED_IN} / {COMBINED_OUT} — панель "
                f"не отнесена ни к серверной, ни к остальным объектам: {text[:70]}")


# Отчёт за период приходит на смену таймлайнам состояния. Таймлайн информативен
# только когда состояние меняется: на здоровом парке он рисует сплошную зелёную
# заливку, то есть не сообщает ничего. Отчёт даёт числа за выбранный период.
# Дашборд «ИБП — серверная» показывает только свою площадку: константа dc_site
# (site из targets-dc.json) подставлена в каждый селектор. Это единственное, что
# отделяет его от общего обзора, поэтому проверяется в каждом выражении.
DC_UID = "ups-dc"
DC_VAR = "dc_site"
DC_SITE_MATCHER = f'site=~"${DC_VAR}"'


def check_dc_dashboard(name: str, dash: dict, errors: list) -> None:
    """Серверная: плитка на каждый ИБП из targets-dc.json и ни одного чужого."""
    if dash.get("uid") != DC_UID:
        return

    panels = dash.get("panels") or []
    variables = (dash.get("templating") or {}).get("list") or []
    if not any(v.get("name") == DC_VAR and v.get("type") == "constant" for v in variables):
        errors.append(f"{name}: нет константы {DC_VAR} — неясно, какая площадка «серверная»")

    tiles = [p for p in panels if p.get("repeat") == "instance"]
    if len(tiles) != 1 or tiles[0].get("type") != "canvas" or not tiles[0].get("maxPerRow"):
        errors.append(f"{name}: нет плитки (canvas, repeat: instance, maxPerRow) —"
                      f" «один ИБП = одна плитка»")

    for title in ("От батареи", "Нет связи", "Мин. остаток"):
        if find_panel(panels, title) is None:
            errors.append(f"{name}: нет счётчика «{title}»")

    for text in iter_strings(dash):
        selectors = text.count('job="snmp"')
        if selectors and selectors != text.count(DC_SITE_MATCHER):
            errors.append(f"{name}: селектор без {DC_SITE_MATCHER} — на экран серверной"
                          f" попадёт ИБП не из targets-dc.json: {text[:70]}")


REPORT_TITLE = "Отчёт за период"

# Колонки отчёта: человекочитаемое имя -> подстрока в выражении панели.
REPORT_COLUMNS = (
    ("доступность за период", 'avg_over_time(up{job="snmp"'),
    ("доступность в процентах", "* 100"),
    ("минуты на батарее", 'avg_over_time((upsOutputSource{job="snmp"'),
    # Переходов должно быть целым: changes() считает смены состояния, а эпизод
    # на батарее даёт две смены (ушёл и вернулся). Без округления вверх в
    # отчёте появляется «2,5 перехода» — число, которого не бывает.
    ("переходы на батарею", "ceil(max by (instance) (changes((upsOutputSource"),
    ("минимальный заряд", "min_over_time(upsEstimatedChargeRemaining"),
    ("максимальная нагрузка", "max_over_time(upsOutputPercentLoad"),
)

# Панели-таймлайны, которые отчёт заменяет.
REPLACED_PANELS = ("Доступность ИБП, 24 часа", "Источник питания, 24 часа")


def find_panel(panels, title):
    """Панель по заголовку на любом уровне вложенности (внутри строк тоже)."""
    for panel in panels:
        if panel.get("title") == title:
            return panel
        found = find_panel(panel.get("panels") or [], title)
        if found is not None:
            return found
    return None


def check_report(name: str, dash: dict, errors: list) -> None:
    """Дашборд должен давать отчёт за период, а не только текущее состояние."""
    panels = dash.get("panels") or []

    for old_title in REPLACED_PANELS:
        if find_panel(panels, old_title) is not None:
            errors.append(
                f"{name}: панель «{old_title}» осталась — на здоровом парке она "
                f"показывает сплошную заливку вместо отчётности "
                f"(замена — «{REPORT_TITLE}»)"
            )

    panel = find_panel(panels, REPORT_TITLE)
    if panel is None:
        errors.append(f"{name}: нет панели «{REPORT_TITLE}»")
        return

    if panel.get("type") != "table":
        errors.append(
            f"{name}: «{REPORT_TITLE}» имеет тип {panel.get('type')!r}, "
            f"ожидается table — отчёт читают по столбцам"
        )

    joined = " ".join(t.get("expr") or "" for t in panel.get("targets") or [])
    for label, marker in REPORT_COLUMNS:
        if marker not in joined:
            errors.append(f"{name}: в «{REPORT_TITLE}» нет колонки «{label}»")

    # Период обязан браться из выбора времени Grafana, иначе отчёт нельзя
    # посчитать «за сутки», «за неделю» или «за месяц».
    if "$__range" not in joined:
        errors.append(
            f"{name}: «{REPORT_TITLE}» не использует $__range — отчёт не будет "
            f"пересчитываться при смене периода"
        )


def check_monitor(name: str, dash: dict, errors: list) -> None:
    """Монитор — первый экран обзора в отдельном дашборде, без «расплывания»."""
    if dash.get("uid") != "ups-monitor":
        return

    panels = dash.get("panels") or []
    stats = [p for p in panels if p.get("type") == "stat"]
    if len(stats) != 8:
        errors.append(
            f"{name}: счётчиков {len(stats)}, ожидается 8 (5 показателей питания "
            f"и связи, «Требует внимания», «Последний опрос», «Парк»)"
        )

    # «Требует внимания» — многорядная stat-плитка. Без фиксированного
    # valueSize Grafana растягивает единственную проблему на всю панель.
    problems = find_panel(panels, "Требует внимания")
    if problems is None:
        errors.append(f"{name}: нет панели «Требует внимания»")
    else:
        options = problems.get("options") or {}
        size = (options.get("text") or {}).get("valueSize")
        if problems.get("type") != "stat" or not isinstance(size, int) or size <= 0:
            errors.append(
                f"{name}: у «Требует внимания» нет фиксированного размера текста "
                f"(options.text.valueSize) — одна проблема растянется на всю панель"
            )

    alerts = find_panel(panels, "Активные алерты")
    if alerts is None or alerts.get("type") != "alertlist":
        errors.append(f"{name}: нет панели «Активные алерты» (type=alertlist)")

    last_poll = find_panel(panels, "Последний опрос ИБП")
    if last_poll is None:
        errors.append(f"{name}: нет панели «Последний опрос ИБП»")

    fleet = find_panel(panels, "Парк")
    if fleet is None:
        errors.append(f"{name}: нет панели «Парк»")

    if not any("/d/ups-overview/" in text for text in iter_strings(dash)):
        errors.append(f"{name}: нет ссылки обратно на «ИБП — обзор»")


# --- «ИБП — стойки ЦОД» и «ИБП — стойки ЦОД — экран» -------------------------
# Сетка стоек — фиксированные слоты (панель с repeat в Grafana 11 растягивается
# на всю ширину ряда и сдвигает колонку справа). Экран дополнительно содержит
# нижний список «требуют внимания»: вертикальный repeat по переменной attention,
# значения которой даёт записанная метрика ups_attention.
RACKS_UID = "ups-racks"
SCREEN_UID = "ups-racks-screen"
RACKS_SLOTS, RACKS_PER_ROW, RACKS_ROW_H = 16, 4, 6
SCREEN_SLOTS, SCREEN_PER_ROW, SCREEN_ROW_H, SCREEN_TOP_H = 11, 4, 6, 4
RACKS_TOP = {"От батареи", "Нет связи", "Байпас", "От сети", "Последний опрос ИБП"}
RACKS_RIGHT = {"От сети", "От батареи", "Не на связи", "Последний опрос ИБП"}
SCREEN_TOP = {"От сети", "От батареи", "Нет связи", "Байпас"}
# в правой колонке экрана три цветных счётчика: «последний опрос» переехал
# в свободную 12-ю клетку сетки
SCREEN_RIGHT = {"От сети", "От батареи", "Не на связи"}


def canvas_labels(panel) -> list:
    """Тексты статичных надписей canvas — так подписаны счётчики «N из M»."""
    root = (panel.get("options") or {}).get("root") or {}
    return [el.get("config", {}).get("text", {}).get("fixed")
            for el in root.get("elements") or []
            if el.get("type") == "text" and el.get("name") == "Подпись"]


def check_selector_sites(name: str, where: str, panel: dict, site_var: str,
                         errors: list) -> None:
    """Каждый селектор панели несёт матчер своей площадки."""
    matcher = f'site=~"${site_var}"'
    for target in panel.get("targets") or []:
        text = target.get("expr") or ""
        if text.count('job="snmp"') != text.count(matcher):
            errors.append(f"{name}: {where}: селектор без {matcher}: {text[:70]}")


def _check_slots_grid(name: str, panels: list, slots_count: int, per_row: int,
                      row_h: int, top_h: int, errors: list) -> list:
    slots = sorted((p for p in panels if 1101 <= (p.get("id") or 0) <= 1100 + slots_count),
                   key=lambda p: p["id"])
    if len(slots) != slots_count:
        errors.append(f"{name}: слотов стоек {len(slots)}, ожидается {slots_count}")
    for k, panel in enumerate(slots, start=1):
        row, col = divmod(k - 1, per_row)
        expect = {"h": row_h, "w": 5, "x": 5 * col, "y": top_h + row_h * row}
        if panel.get("type") != "canvas" or panel.get("gridPos") != expect:
            errors.append(f"{name}: слот {k} должен быть canvas с gridPos {expect}, "
                          f"сейчас {panel.get('type')} {panel.get('gridPos')}")
        # ^…$ — точное совпадение («№1.1» не захватывает «№1.10»); location!=""
        # — пустая константа (свободный слот) не подхватывает ИБП без location
        matcher = f'location!="", location=~"^$slot_{k:02d}$"'
        for target in panel.get("targets") or []:
            text = target.get("expr") or ""
            if text.count('job="snmp"') != text.count(matcher):
                errors.append(f"{name}: слот {k}: селектор без {matcher}: {text[:70]}")
    if slots:
        fields = {el.get("name"): (el.get("config") or {}).get("text", {}).get("field")
                  for el in (slots[0].get("options") or {}).get("root", {}).get("elements") or []
                  if el.get("type") == "metric-value"}
        if fields.get("Имя") != "location" or "Ряд" in fields:
            errors.append(
                f"{name}: на плитке крупное имя должно быть только русское (location), "
                f"без технического имени; сейчас {fields}")
        if fields.get("Нагрузка") != "Нагрузка" or "Остаток" in fields:
            errors.append(f"{name}: на плитке должна быть нагрузка %, а не остаток "
                          f"до разряда; сейчас {fields}")
        if fields.get("Температура") != "Температура":
            errors.append(f"{name}: на плитке нет температуры батареи "
                          f"(элемент «Температура») — она показывается над нагрузкой")
    return slots


def _check_rack_matchers(name: str, panels: list, errors: list) -> None:
    for p in panels:
        if p.get("type") != "canvas":
            continue
        x = (p.get("gridPos") or {}).get("x")
        site_var = "summary_site" if x == 20 or p.get("repeat") == "attention" else "racks_site"
        where = "сводка по площадке" if x == 20 else f"панель {p.get('id')}"
        check_selector_sites(name, where, p, site_var, errors)


def check_racks(name: str, dash: dict, errors: list) -> None:
    if dash.get("uid") != RACKS_UID:
        return

    panels = dash.get("panels") or []
    variables = {v.get("name"): v for v in (dash.get("templating") or {}).get("list") or []}

    for var in ["racks_site", "summary_site"] + \
               ["slot_%02d" % k for k in range(1, RACKS_SLOTS + 1)]:
        if (variables.get(var) or {}).get("type") != "constant":
            errors.append(f"{name}: нет константы {var} — без неё неясно, что показывать")

    repeated = [p.get("id") for p in panels if p.get("repeat")]
    if repeated:
        errors.append(
            f"{name}: панели с repeat {repeated} — повторяющаяся панель разворачивается "
            f"на всю ширину и сдвигает колонку «Сводная по площадке» вниз; стойки "
            f"должны быть отдельными панелями-слотами")

    slots = _check_slots_grid(name, panels, RACKS_SLOTS, RACKS_PER_ROW, RACKS_ROW_H, 3, errors)

    canvases = [p for p in panels if p.get("type") == "canvas" and p not in slots]
    top = {label for p in canvases if p["gridPos"]["y"] == 0 for label in canvas_labels(p)}
    right = {label for p in canvases if p["gridPos"]["x"] == 20 for label in canvas_labels(p)}
    if top != RACKS_TOP:
        errors.append(f"{name}: счётчики сверху {sorted(top)} вместо {sorted(RACKS_TOP)}")
    if right != RACKS_RIGHT:
        errors.append(f"{name}: колонка «Сводная по площадке» {sorted(right)} "
                      f"вместо {sorted(RACKS_RIGHT)}")

    _check_rack_matchers(name, panels, errors)

    header = [p for p in panels if p.get("type") == "text"]
    if len(header) != 1 or header[0].get("gridPos", {}).get("x") != 20:
        errors.append(f"{name}: нет заголовка «Сводная по площадке» в правой колонке (x=20)")


def check_screen(name: str, dash: dict, errors: list) -> None:
    if dash.get("uid") != SCREEN_UID:
        return

    panels = dash.get("panels") or []
    variables = {v.get("name"): v for v in (dash.get("templating") or {}).get("list") or []}

    for var in ["racks_site", "summary_site"] + \
               ["slot_%02d" % k for k in range(1, SCREEN_SLOTS + 1)]:
        if (variables.get(var) or {}).get("type") != "constant":
            errors.append(f"{name}: нет константы {var} — без неё неясно, что показывать")

    attention = variables.get("attention") or {}
    if attention.get("type") != "query":
        errors.append(f"{name}: нет переменной attention — нижний список не наполнится")
    else:
        query = str(attention.get("query") or "")
        for part in ("query_result(", "ups_attention", 'job="snmp"', 'site=~"$summary_site"'):
            if part not in query:
                errors.append(f"{name}: запрос переменной attention без {part}: {query[:80]}")
        if not attention.get("regex"):
            errors.append(f"{name}: у переменной attention нет regex для разбора instance")

    slots = _check_slots_grid(name, panels, SCREEN_SLOTS, SCREEN_PER_ROW, SCREEN_ROW_H,
                              SCREEN_TOP_H, errors)

    for panel in slots:
        if panel.get("repeat"):
            errors.append(f"{name}: слот с repeat — панель развернётся на всю ширину")

    canvases = [p for p in panels if p.get("type") == "canvas" and p not in slots]
    top = {label for p in canvases if p["gridPos"]["y"] == 0 for label in canvas_labels(p)}
    right = {label for p in canvases if p["gridPos"]["x"] == 20 for label in canvas_labels(p)}
    if top != SCREEN_TOP:
        errors.append(f"{name}: счётчики сверху {sorted(top)} вместо {sorted(SCREEN_TOP)}")
    if right != SCREEN_RIGHT:
        errors.append(f"{name}: колонка «Сводная по площадке» {sorted(right)} "
                      f"вместо {sorted(SCREEN_RIGHT)}")

    # «Последний опрос ИБП» — в свободной 12-й клетке сетки
    poll = [p for p in canvases
            if p.get("gridPos") == {"h": SCREEN_ROW_H, "w": 5, "x": 15,
                                    "y": SCREEN_TOP_H + 2 * SCREEN_ROW_H}]
    if len(poll) != 1 or canvas_labels(poll[0]) != ["Последний опрос ИБП"]:
        errors.append(f"{name}: в 12-й клетке сетки (x=15, y=16) должна быть плитка "
                      f"«Последний опрос ИБП» — она занимает свободное место после стоек")

    attention_panels = [p for p in panels if p.get("repeat") == "attention"]
    if len(attention_panels) != 1:
        errors.append(f"{name}: нижний список — ровно одна панель с repeat: attention "
                      f"(сейчас {len(attention_panels)})")
    for panel in attention_panels:
        grid = panel.get("gridPos") or {}
        if panel.get("repeatDirection") != "v":
            errors.append(f"{name}: нижний список должен повторяться вертикально "
                          f"(repeatDirection: v) — иначе он развернётся на всю ширину")
        if grid.get("x") != 0 or grid.get("w") != 24:
            errors.append(f"{name}: нижний список должен занимать всю ширину "
                          f"(24 колонки), сейчас x={grid.get('x')} w={grid.get('w')}")
        for target in panel.get("targets") or []:
            text = target.get("expr") or ""
            if text.count('job="snmp"') != text.count('instance="$attention"'):
                errors.append(f"{name}: нижний список: плитка должна фильтроваться "
                              f'точным совпадением instance="$attention": {text[:70]}')

    _check_rack_matchers(name, panels, errors)


def check_slot_names(dashes: dict, errors: list) -> None:
    """Слоты стоек на двух дашбордах — одни и те же названия."""
    racks = next((d for d in dashes.values() if d.get("uid") == RACKS_UID), None)
    screen = next((d for d in dashes.values() if d.get("uid") == SCREEN_UID), None)
    if not racks or not screen:
        return

    def slots(dash, count):
        variables = {v.get("name"): v for v in (dash.get("templating") or {}).get("list") or []}
        return [str((variables.get("slot_%02d" % k) or {}).get("query") or "")
                for k in range(1, count + 1)]

    left = slots(racks, SCREEN_SLOTS)
    for k, (a, b) in enumerate(zip(left, slots(screen, SCREEN_SLOTS)), start=1):
        if a != b:
            errors.append(
                f"ups-racks-screen.json: слот slot_{k:02d} «{b}», а в ups-racks.json «{a}» — "
                f"стойка попадёт на один экран и пропадёт с другого")


def main() -> int:
    ap = argparse.ArgumentParser(description="Семантические проверки дашбордов Grafana")
    ap.add_argument("--dir", default=str(REPO / "grafana" / "dashboards"),
                    help="каталог с дашбордами (по умолчанию grafana/dashboards)")
    ap.add_argument("--no-groups", action="store_true",
                    help="не проверять копии дашбордов для групп")
    args = ap.parse_args()

    dash_dir = Path(args.dir)
    files = sorted(dash_dir.glob("*.json"))
    if not files:
        print(f"нет дашбордов в {dash_dir}", file=sys.stderr)
        return 1

    errors: list = []
    dashes: dict = {}
    uids: dict = {}
    panels_total = 0
    links_total = 0

    for path in files:
        name = path.name
        try:
            dash = load(path)
        except json.JSONDecodeError as exc:
            errors.append(f"{name}: некорректный JSON ({exc})")
            continue
        dashes[name] = dash
        uid = dash.get("uid")
        if uid:
            uids[uid] = name
        else:
            errors.append(f"{name}: нет uid — на такой дашборд нельзя дать ссылку")
        ids: dict = {}
        collect_ids(dash.get("panels") or [], ids, errors, name)
        panels_total += check_container(name, dash.get("panels") or [], errors)
        # «Отчёт за период» — требование обзора. У монитора другая задача:
        # крупные показатели и список проблем, отчёт там не нужен.
        if path.name == "ups-overview.json":
            check_report(name, dash, errors)
        check_monitor(name, dash, errors)
        check_dc_dashboard(name, dash, errors)
        check_combined(name, dash, errors)
        check_racks(name, dash, errors)
        check_screen(name, dash, errors)
        check_repeats(name, dash, errors)
        check_repeat_variables(name, dash, errors)
        check_threshold_colors(name, dash, errors)
        check_runtime(name, dash, errors)

    for name, dash in dashes.items():
        links_total += check_links(name, dash, set(uids), errors)

    check_slot_names(dashes, errors)

    groups_checked = 0
    if not args.no_groups:
        module = load_groups_module()
        if module is not None:
            groups_checked = check_group_copies(module, dashes, errors)

    if errors:
        print(f"Проверка дашбордов: проблем — {len(errors)}\n", file=sys.stderr)
        for msg in errors:
            print(f"  * {msg}", file=sys.stderr)
        return 1

    print(f"Дашборды OK: файлов {len(dashes)}, панелей {panels_total}, "
          f"внутренних ссылок {links_total}")
    if groups_checked:
        print(f"Копии групп OK: собрано и проверено {groups_checked} "
              f"(варианты regex по location и список площадок), "
              f"ссылки ведут на сами копии, фильтр доступа подставляется во все выражения")
    return 0


if __name__ == "__main__":
    sys.exit(main())
