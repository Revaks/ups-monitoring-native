#!/usr/bin/env bash
# =====================================================================
#  diagnose.sh — быстрая диагностика «все ИБП без связи».
#
#  Собирает факты по цепочке Grafana → Prometheus → snmp_exporter → ИБП
#  и печатает, где именно обрыв. Ничего не меняет.
#
#  Запуск: sudo bash tools/diagnose.sh [--dir /opt/ups-monitoring-native]
# =====================================================================
set -uo pipefail

DIR="/opt/ups-monitoring-native"
while [ $# -gt 0 ]; do
  case "$1" in
    --dir) DIR="${2:?--dir требует путь}"; shift 2 ;;
    -h|--help) sed -n '2,10p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "неизвестный аргумент: $1" >&2; exit 2 ;;
  esac
done

[ -d "$DIR" ] || { echo "нет каталога $DIR" >&2; exit 1; }

# Настройки из .env (порты и каталоги логов)
get_env() {
  local f="$DIR/.env" key="$1" def="$2" val=""
  [ -f "$f" ] && val="$(sed -n "s/^${key}=//p" "$f" | head -n 1)"
  printf '%s' "${val:-$def}"
}
DATA_DIR="$(get_env DATA_DIR "$DIR/data")"
LOG_DIR="$(get_env LOG_DIR "$DATA_DIR")"
PROM_PORT="$(get_env PROMETHEUS_PORT 9090)"
EXP_PORT="$(get_env SNMP_EXPORTER_PORT 9116)"

say() { printf '\n=== %s\n' "$*"; }
ok()  { printf '  OK   %s\n' "$*"; }
bad() { printf '  !!!  %s\n' "$*"; }

echo "Каталог установки: $DIR"
echo "Логи: $LOG_DIR | Prometheus :$PROM_PORT | snmp_exporter :$EXP_PORT"

say "Процессы"
if pgrep -af 'snmp_exporter' >/dev/null 2>&1; then
  ok "snmp_exporter запущен"
else
  bad "snmp_exporter НЕ запущен — все ИБП будут без связи"
fi
if pgrep -af 'prometheus' >/dev/null 2>&1; then
  ok "prometheus запущен"
else
  bad "prometheus НЕ запущен — дашборды покажут «нет данных», а не «нет связи»"
fi

say "snmp_exporter: последние ошибки"
if [ -f "$LOG_DIR/snmp_exporter.log" ]; then
  grep -iE 'level=(error|fatal)|Error loading config' "$LOG_DIR/snmp_exporter.log" | tail -n 5 \
    || echo "  (ошибок в логе нет)"
  echo "  последняя строка: $(tail -n 1 "$LOG_DIR/snmp_exporter.log")"
else
  bad "нет файла $LOG_DIR/snmp_exporter.log"
fi

say "Prometheus: последние ошибки опроса"
if [ -f "$LOG_DIR/prometheus.log" ]; then
  grep -iE 'level=(error|warn)' "$LOG_DIR/prometheus.log" | tail -n 5 \
    || echo "  (ошибок в логе нет)"
else
  bad "нет файла $LOG_DIR/prometheus.log"
fi

say "Prometheus: состояние целей"
targets="$(curl -fsS "http://127.0.0.1:$PROM_PORT/api/v1/targets" 2>/dev/null)"
if [ -z "$targets" ]; then
  bad "Prometheus не отвечает на 127.0.0.1:$PROM_PORT"
else
  echo "$targets" | python3 -c '
import json, sys
data = json.load(sys.stdin)["data"]["activeTargets"]
up = sum(1 for t in data if t["health"] == "up")
down = [t for t in data if t["health"] != "up"]
print("  целей: {}, up: {}, не up: {}".format(len(data), up, len(down)))
for t in down[:5]:
    err = (t.get("lastError") or "").strip()
    print("    {}: {} {}".format(t["labels"].get("instance", "?"), t["health"], err[:120]))
' 2>/dev/null || bad "не удалось разобрать ответ Prometheus"
fi

say "Прямой опрос snmp_exporter (module=ups)"
ip="$(python3 - "$DIR/targets-dc.json" 2>/dev/null <<'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    print(data[0]["targets"][0] if data else "")
except Exception:
    print("")
PY
)"
if [ -z "$ip" ]; then
  echo "  (в targets-dc.json нет ИБП — пропускаю)"
elif ! command -v curl >/dev/null 2>&1; then
  bad "нет curl — пропускаю"
else
  out="$(curl -fsS "http://127.0.0.1:$EXP_PORT/snmp?target=$ip&module=ups" 2>&1 | head -n 5)"
  if printf '%s' "$out" | grep -q '^up '; then
    ok "экспортёр отвечает по цели $ip: $(printf '%s' "$out" | head -n 1)"
  else
    bad "экспортёр не отдал метрики по $ip: $(printf '%s' "$out" | head -n 1)"
    echo "     если тут «Error loading config» — виноват snmp.yml,"
    echo "     если «timeout»/«no response» — до ИБП не доходит SNMP."
  fi
fi

say "Файлы конфигурации"
for f in snmp.yml prometheus.yml metric-map.rules.yml; do
  if [ -f "$DIR/$f" ]; then
    ok "$f: $(wc -c <"$DIR/$f") байт, CR: $(tr -cd '\r' <"$DIR/$f" | wc -c)"
  else
    bad "нет $DIR/$f"
  fi
done
if [ -f "$DATA_DIR/prometheus.yml" ]; then
  ok "рабочий конфиг Prometheus есть: $DATA_DIR/prometheus.yml"
  grep -q 'rule_files' "$DATA_DIR/prometheus.yml" \
    && echo "     rule_files: $(grep -A1 '^rule_files:' "$DATA_DIR/prometheus.yml" | tail -n 1)" \
    || echo "     rule_files в конфиге нет (правило приведения метрик отключено)"
else
  bad "нет рабочего конфига $DATA_DIR/prometheus.yml"
fi

say "Модули snmp.yml"
if [ -f "$DIR/snmp.yml" ]; then
  grep -nE '^  [a-zA-Z0-9_]+:$' "$DIR/snmp.yml" | sed 's/^/  /'
fi

say "Проверка конфига Prometheus"
promtool_bin="$(ls "$DIR"/bin/prometheus-*/promtool 2>/dev/null | head -n 1)"
if command -v promtool >/dev/null 2>&1; then
  promtool check config "$DATA_DIR/prometheus.yml" 2>&1 | tail -n 3
elif [ -n "$promtool_bin" ]; then
  "$promtool_bin" check config "$DATA_DIR/prometheus.yml" 2>&1 | tail -n 3
else
  echo "  (promtool не найден в $DIR/bin — пропускаю)"
fi

echo
echo "Если выше всё OK, а ИБП всё равно «нет связи» — пришлите этот вывод:"
echo "  sudo bash tools/diagnose.sh > /tmp/diagnose.txt"
