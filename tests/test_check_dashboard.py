#!/usr/bin/env python3
"""Проверки для tools/check-dashboard.py — правила настенных экранов.

Каждый тест ломает дашборд одним конкретным способом и ждёт, что проверка это
заметит. Такие поломки на экране видны только глазами, а в JSON выглядят
правдоподобно: колонка с горизонтальным повтором уезжает вниз, колонка без
своей переменной показывает весь ЦОД, первая колонка без «всего остального»
прячет ИБП, имя со скобками оставляет плитку пустой, а ноль минут на сети
красит исправный ИБП.

Запуск из корня репозитория:

    python3 -m unittest discover -s tests -p 'test_*.py'

Зависимостей нет — только стандартная библиотека.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DASHBOARDS = {name: REPO / "grafana" / "dashboards" / f"{name}.json"
              for name in ("ups-combined", "ups-dc", "ups-overview", "ups-monitor")}
# Маркер исключения «ноль минут на сети»: им управляются выражения остатка.
ON_LINE_ZERO = "unless on (instance"


def load_checker():
    # в имени файла дефис — импорт по пути, как это делает CI для grafana-groups.py
    path = REPO / "tools" / "check-dashboard.py"
    spec = importlib.util.spec_from_file_location("check_dashboard", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load(name: str) -> dict:
    return json.loads(DASHBOARDS[name].read_text(encoding="utf-8"))


def iter_panels(panels):
    for panel in panels:
        yield panel
        yield from iter_panels(panel.get("panels") or [])


def panel_of(dash: dict, repeat: str) -> dict:
    return next(p for p in dash["panels"] if p.get("repeat") == repeat)


def panel_by_id(dash: dict, pid) -> dict:
    return next(p for p in iter_panels(dash["panels"]) if p.get("id") == pid)


def panel_by_title(dash: dict, title: str) -> dict:
    return next(p for p in iter_panels(dash["panels"]) if p.get("title") == title)


def first_row_panel(dash: dict) -> dict:
    """Первая панель внутри повторяющейся строки «ИБП: $instance» обзора."""
    return next(p for p in panel_by_id(dash, 102)["panels"] if p.get("targets"))


def variable_of(dash: dict, name: str) -> dict:
    return next(v for v in dash["templating"]["list"] if v["name"] == name)


def counter_of(dash: dict, word: str) -> dict:
    return next(p for p in dash["panels"]
                if p["type"] == "stat" and p["targets"][0]["legendFormat"] == f"{{{{zone}}}} · {word}")


def target_of(panel: dict, frame: str) -> dict:
    """Запрос плитки по имени кадра — у этих запросов нет legendFormat."""
    return next(t for t in panel["targets"] if f'"m", "{frame}", "", "")' in t["expr"])


def to_regex_match(panel: dict, var: str) -> dict:
    """Вернуть панели с повтором фильтр регулярным выражением — как было до исправления."""
    pattern = rf'(\w+)\s*(?:=~|=)\s*"\${var}"'
    for target in panel["targets"]:
        target["expr"] = re.sub(pattern, rf'\1=~"${var}"', target["expr"])
    return panel


def threshold_steps(panel: dict) -> list:
    return panel["fieldConfig"]["defaults"]["thresholds"]["steps"]


class CheckerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.checker = load_checker()

    def errors_for(self, name: str, dash: dict) -> list:
        """Общие правила дашборда: повтор, цвета порогов, остаток до разряда."""
        errors: list = []
        self.checker.check_repeats(name, dash, errors)
        self.checker.check_repeat_variables(name, dash, errors)
        self.checker.check_threshold_colors(name, dash, errors)
        self.checker.check_runtime(name, dash, errors)
        return errors

    def assert_rejected(self, name: str, broken: dict, *needles: str) -> None:
        errors = self.errors_for(name, broken)
        self.assertTrue(errors, "сломанный дашборд принят без единой жалобы")
        for needle in needles:
            self.assertTrue(any(needle in msg for msg in errors),
                            f"ни одна жалоба не называет {needle!r}: {errors}")


class CombinedDashboard(CheckerCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.dash = load("ups-combined")

    def errors_for(self, name, dash):
        errors = super().errors_for(name, dash)
        self.checker.check_combined(name, dash, errors)
        self.checker.check_repeat_variables(name, dash, errors)
        return errors

    def complaints(self, broken: dict) -> list:
        """Жалобы, вызванные именно этой поломкой: на исправном дашборде их нет."""
        baseline = set(self.errors_for("ups-combined.json", self.dash))
        return [msg for msg in self.errors_for("ups-combined.json", broken) if msg not in baseline]

    def assert_rejected(self, broken: dict, *needles: str) -> None:
        complaints = self.complaints(broken)
        self.assertTrue(complaints, "сломанный дашборд принят без единой жалобы")
        for needle in needles:
            self.assertTrue(any(needle in msg for msg in complaints),
                            f"ни одна жалоба не называет {needle!r}: {complaints}")

    def test_repository_dashboard_is_clean(self):
        self.assertEqual(self.errors_for("ups-combined.json", self.dash), [])

    def test_column_with_horizontal_repeat_is_rejected(self):
        # горизонтальный повтор занимает всю ширину сетки: остальные колонки
        # уезжают вниз — так в v1.10.0 «пропадал» правый столбец
        broken = copy.deepcopy(self.dash)
        panel_of(broken, "dc_col2")["repeatDirection"] = "h"
        self.assert_rejected(broken, "dc_col2")

    def test_column_that_is_not_a_canvas_is_rejected(self):
        broken = copy.deepcopy(self.dash)
        panel_of(broken, "dc_col3")["type"] = "stat"
        self.assert_rejected(broken, "dc_col3")

    def test_missing_sites_column_is_rejected(self):
        broken = copy.deepcopy(self.dash)
        broken["panels"] = [p for p in broken["panels"] if p.get("repeat") != "instance_rest"]
        self.assert_rejected(broken, "instance_rest")

    def test_column_filtered_by_another_variable_is_rejected(self):
        # без фильтра по своей переменной колонка показывает весь ЦОД, а не свой ряд
        broken = copy.deepcopy(self.dash)
        for target in panel_of(broken, "dc_col2")["targets"]:
            target["expr"] = target["expr"].replace("$dc_col2", "$dc_col1")
        self.assert_rejected(broken, "dc_col2")

    def test_column_filtered_by_regex_is_rejected(self):
        # Grafana подставляет значение переменной в регулярное выражение как есть:
        # ИБП «Шкаф 2 (осн)» не совпадёт сам с собой, и его плитка останется
        # без данных («Field not found»). В повторе значение одно — нужно «=».
        broken = copy.deepcopy(self.dash)
        to_regex_match(panel_of(broken, "dc_col3"), "dc_col3")
        self.assert_rejected(broken, "dc_col3", "точн")

    def test_column_with_selectors_outside_its_zone_is_rejected(self):
        # селектор серверной в колонке площадок: в копию группы доедет чужое
        broken = copy.deepcopy(self.dash)
        for target in panel_of(broken, "instance_rest")["targets"]:
            target["expr"] = target["expr"].replace('site!~"$dc_site"', 'site=~"$dc_site"')
        self.assert_rejected(broken, "instance_rest")

    def test_first_column_that_is_not_a_catch_all_is_rejected(self):
        # ИБП с неподходящим рядом не попадёт ни в одну колонку — пропадет с экрана
        broken = copy.deepcopy(self.dash)
        variable_of(broken, "dc_col1")["query"] = (
            'query_result(up{job="snmp", site=~"$dc_site", location=~"Ряд 1.*"})')
        self.assert_rejected(broken, "dc_col1")

    def test_counter_with_one_row_is_rejected(self):
        broken = copy.deepcopy(self.dash)
        target = counter_of(broken, "от батареи")["targets"][0]
        target["expr"] = target["expr"].split("\nor\n")[0]
        self.assert_rejected(broken, "от батареи", "Площадки")

    def test_counter_without_row_legend_is_rejected(self):
        # легенда «{{zone}} · нет связи» — единственная подпись строк: заголовка у счётчика нет
        broken = copy.deepcopy(self.dash)
        counter_of(broken, "нет связи")["targets"][0]["legendFormat"] = "нет связи"
        self.assert_rejected(broken, "нет связи")

    def test_repeat_variable_without_multivalue_is_rejected(self):
        # повтор по переменной без multi даёт одну плитку вместо колонки
        broken = copy.deepcopy(self.dash)
        variable_of(broken, "dc_col3")["multi"] = False
        self.assert_rejected(broken, "dc_col3")

    def test_repeat_variable_without_all_option_is_rejected(self):
        broken = copy.deepcopy(self.dash)
        variable_of(broken, "instance_rest")["includeAll"] = False
        self.assert_rejected(broken, "instance_rest")

    def test_repeat_variable_listing_history_is_rejected(self):
        # label_values смотрит на весь период экрана: убранный или переименованный
        # ИБП остаётся в списке до 6 часов плиткой «Field not found»
        broken = copy.deepcopy(self.dash)
        variable_of(broken, "dc_col2")["query"] = (
            'label_values(up{job="snmp", site=~"$dc_site", location=~"Ряд 2.*"}, instance)')
        self.assert_rejected(broken, "dc_col2", "query_result")

    def test_counter_with_array_threshold_color_is_rejected(self):
        # так в v1.10.1 падал счётчик «В сети»: TypeError …toLowerCase is not a function
        broken = copy.deepcopy(self.dash)
        threshold_steps(counter_of(broken, "в сети"))[0]["color"] = ["#1E88E5"]
        self.assert_rejected(broken, "цвет порога", "в сети")

    def test_tile_counting_zero_minutes_on_line_is_rejected(self):
        # карта Net Agent на сети отдаёт 0 минут: без исключения плитка краснеет
        broken = copy.deepcopy(self.dash)
        panel = panel_of(broken, "dc_col2")
        target_of(panel, "Остаток")["expr"] = target_of(panel, "Остаток")["expr"].replace(ON_LINE_ZERO, "and on (instance")
        self.assert_rejected(broken, "Net Agent", "Остаток")

    def test_tile_coloring_zero_minutes_on_line_is_rejected(self):
        broken = copy.deepcopy(self.dash)
        panel = panel_of(broken, "instance_rest")
        target = target_of(panel, "Остаток цвет")
        target["expr"] = target["expr"].replace("== 0 " + ON_LINE_ZERO, "== 0 and on (instance")
        self.assert_rejected(broken, "Остаток цвет", "Net Agent")


class OtherDashboards(CheckerCase):
    """«ИБП — серверная», обзор и монитор — те же правила, без специфики колонок."""

    def test_repository_dashboards_are_clean(self):
        for name, dash in DASHBOARDS.items():
            with self.subTest(dashboard=name):
                self.assertEqual(self.errors_for(f"{name}.json", load(name)), [])

    def test_dc_tile_filtered_by_regex_is_rejected(self):
        broken = load("ups-dc")
        to_regex_match(panel_of(broken, "instance"), "instance")
        self.assert_rejected("ups-dc.json", broken, "точн", "instance")

    def test_site_card_filtered_by_regex_is_rejected(self):
        # карточки площадок повторяются по переменной site: название площадки
        # со скобками в регулярном выражении тоже не совпадёт само с собой
        broken = load("ups-overview")
        to_regex_match(panel_by_id(broken, 400), "site")
        self.assert_rejected("ups-overview.json", broken, "точн", "site")

    def test_row_panels_may_use_regex_match(self):
        # внутри повторяющейся строки Grafana форматирует мультивыбор как regex;
        # точное «=» там ломает запрос при выборе нескольких ИБП (v1.12.2)
        broken = load("ups-overview")
        inner = to_regex_match(first_row_panel(broken), "instance")
        self.assertEqual(self.errors_for("ups-overview.json", broken), [])
        self.assertIn('instance=~"$instance"', inner["targets"][0]["expr"])

    def test_row_repeat_variable_listing_history_is_rejected(self):
        for name in ("ups-dc", "ups-overview"):
            with self.subTest(dashboard=name):
                broken = load(name)
                variable_of(broken, "instance")["query"] = 'label_values(up{job="snmp"}, instance)'
                self.assert_rejected(f"{name}.json", broken, "instance", "query_result")

    def test_array_threshold_color_is_rejected(self):
        broken = load("ups-dc")
        threshold_steps(panel_by_title(broken, "Мин. остаток"))[-1]["color"] = ["transparent", None]
        self.assert_rejected("ups-dc.json", broken, "цвет порога", "Мин. остаток")

    def test_min_runtime_stat_counting_zero_minutes_on_line_is_rejected(self):
        for name, title in (("ups-dc", "Мин. остаток"), ("ups-overview", "Мин. автономия"),
                            ("ups-monitor", "Мин. автономия")):
            with self.subTest(dashboard=name):
                broken = load(name)
                target = panel_by_title(broken, "Мин. остаток" if name == "ups-dc" else "Мин. автономия")["targets"][0]
                target["expr"] = target["expr"].replace(ON_LINE_ZERO, "and on (instance")
                self.assert_rejected(f"{name}.json", broken, "Net Agent", title)

    def test_plain_runtime_selector_without_exclusion_is_rejected(self):
        # таблица обзора, карточки площадок и схема питания считают остаток тем же селектором
        broken = load("ups-overview")
        target = panel_by_id(broken, 200)["targets"][3]
        target["expr"] = target["expr"].replace(ON_LINE_ZERO, "and on (instance")
        self.assert_rejected("ups-overview.json", broken, "Net Agent", "Состояние всех ИБП")


if __name__ == "__main__":
    unittest.main()
