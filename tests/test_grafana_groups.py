#!/usr/bin/env python3
"""Проверки tools/grafana-groups.py: копии дашбордов не показывают чужие ИБП.

Копия группы фильтрует запросы (`site=~…`), но список ИБП в переменных
колонок — явные имена. Без отдельной фильтрации копия рисует пустые плитки
чужих ИБП; тесты проверяют, что из списков остаются только ИБП группы.

Запуск из корня репозитория:

    python3 -m unittest discover -s tests -p 'test_*.py'
"""

from __future__ import annotations

import importlib.util
import copy
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def load_tool():
    path = REPO / "tools" / "grafana-groups.py"
    spec = importlib.util.spec_from_file_location("grafana_groups", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def dash_with(names):
    return {
        "templating": {"list": [{
            "name": "dc_col1", "type": "custom", "query": ",".join(names),
            "definition": ",".join(names), "multi": True, "includeAll": True,
            "allValue": ".*", "options": [{"selected": True, "text": "All", "value": "$__all"}]}],
        },
        "panels": [],
    }


INSTANCES = {
    "dc-1": {"site": "ЦОД", "location": "Стойка №1.1"},
    "dc-2": {"site": "ЦОД", "location": "Стойка №1.2"},
    "sw-1": {"site": "Площадка №1", "location": "Узел №1"},
}


class CustomVariableFiltering(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tool = load_tool()

    def filters(self, sites=None, location=None):
        return self.tool.group_filters({"sites": sites, "location_filter": location})

    def test_foreign_instances_are_dropped(self):
        dash = dash_with(["dc-1", "dc-2", "sw-1"])
        dropped = self.tool.filter_custom_variables(
            dash, self.filters(sites=["ЦОД"]), INSTANCES)
        self.assertEqual(dropped, 1)
        var = dash["templating"]["list"][0]
        self.assertEqual(var["query"], "dc-1,dc-2")
        self.assertEqual(var["definition"], "dc-1,dc-2")
        self.assertEqual([o["text"] for o in var["options"]], ["All", "dc-1", "dc-2"])

    def test_location_filter_is_applied(self):
        dash = dash_with(["dc-1", "dc-2"])
        dropped = self.tool.filter_custom_variables(
            dash, self.filters(location="Стойка №1[.]1"), INSTANCES)
        self.assertEqual(dropped, 1)
        self.assertEqual(dash["templating"]["list"][0]["query"], "dc-1")

    def test_group_without_filters_keeps_everything(self):
        dash = dash_with(["dc-1", "sw-1"])
        dropped = self.tool.filter_custom_variables(dash, [], INSTANCES)
        self.assertEqual(dropped, 0)
        self.assertEqual(dash["templating"]["list"][0]["query"], "dc-1,sw-1")

    def test_unknown_instance_is_kept(self):
        # новый ИБП ещё не попал в серию up — его не прячем
        dash = dash_with(["dc-1", "new-1"])
        dropped = self.tool.filter_custom_variables(
            dash, self.filters(sites=["ЦОД"]), INSTANCES)
        self.assertEqual(dropped, 0)
        self.assertEqual(dash["templating"]["list"][0]["query"], "dc-1,new-1")

    def test_query_variables_are_not_touched(self):
        dash = dash_with(["dc-1"])
        dash["templating"]["list"].append({
            "name": "site_col1", "type": "query",
            "query": 'query_result(up{job="snmp"})'})
        before = copy.deepcopy(dash)
        self.tool.filter_custom_variables(dash, self.filters(sites=["ЦОД"]), INSTANCES)
        self.assertEqual(dash["templating"]["list"][1], before["templating"]["list"][1])


if __name__ == "__main__":
    unittest.main()
