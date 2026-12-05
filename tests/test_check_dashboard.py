#!/usr/bin/env python3
"""Проверки для tools/check-dashboard.py — правила совмещённого дашборда.

Каждый тест ломает grafana/dashboards/ups-combined.json одним конкретным
способом и ждёт, что `check_combined` это заметит. Такие поломки на экране
видны только глазами, а в JSON выглядят правдоподобно: колонка с
горизонтальным повтором уезжает вниз, колонка без своей переменной показывает
весь ЦОД, а первая колонка без «всего остального» прячет ИБП.

Запуск из корня репозитория:

    python3 -m unittest discover -s tests -p 'test_*.py'

Зависимостей нет — только стандартная библиотека.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DASHBOARD = REPO / "grafana" / "dashboards" / "ups-combined.json"


def load_checker():
    # в имени файла дефис — импорт по пути, как это делает CI для grafana-groups.py
    path = REPO / "tools" / "check-dashboard.py"
    spec = importlib.util.spec_from_file_location("check_dashboard", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def panel_of(dash: dict, repeat: str) -> dict:
    return next(p for p in dash["panels"] if p.get("repeat") == repeat)


def variable_of(dash: dict, name: str) -> dict:
    return next(v for v in dash["templating"]["list"] if v["name"] == name)


def counter_of(dash: dict, word: str) -> dict:
    return next(p for p in dash["panels"]
                if p["type"] == "stat" and p["targets"][0]["legendFormat"] == f"{{{{zone}}}} · {word}")


class CombinedDashboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.checker = load_checker()
        cls.dash = json.loads(DASHBOARD.read_text(encoding="utf-8"))

    def errors_for(self, dash: dict) -> list:
        errors: list = []
        self.checker.check_combined("ups-combined.json", dash, errors)
        return errors

    def complaints(self, broken: dict) -> list:
        """Жалобы, вызванные именно этой поломкой: на исправном дашборде их нет."""
        baseline = set(self.errors_for(self.dash))
        return [msg for msg in self.errors_for(broken) if msg not in baseline]

    def assert_rejected(self, broken: dict, *needles: str) -> None:
        complaints = self.complaints(broken)
        self.assertTrue(complaints, "сломанный дашборд принят без единой жалобы")
        for needle in needles:
            self.assertTrue(any(needle in msg for msg in complaints),
                            f"ни одна жалоба не называет {needle!r}: {complaints}")

    def test_repository_dashboard_is_clean(self):
        self.assertEqual(self.errors_for(self.dash), [])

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
            'label_values(up{job="snmp", site=~"$dc_site", location=~"Ряд 1.*"}, instance)')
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


if __name__ == "__main__":
    unittest.main()
