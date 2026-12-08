#!/usr/bin/env bash
# =====================================================================
#  apply-update.sh — обновить файлы установки из архива исходников.
#
#  Нужен, когда нет смысла переносить весь офлайн-пакет (259 МБ) ради
#  изменений в дашбордах, конфигах и скриптах: бинарники и база уже на
#  сервере. Скрипт раскладывает только текстовые файлы репозитория.
#
#  Что НЕ трогается: .env, targets.yml, targets-dc.json, bin/, data/,
#  grafana/dashboards-groups/ (копии групп) и provisioning групп —
#  то есть секреты, списки ИБП и сгенерированные файлы.
#
#  Запуск (из распакованного архива исходников, от root):
#    sudo bash tools/apply-update.sh                 # обновить /opt/ups-monitoring-native
#    sudo bash tools/apply-update.sh --dir /opt/ups-monitoring-native --no-restart
#    sudo bash tools/apply-update.sh --groups /root/groups.json
#
#  После копирования перезапускает systemd-юнит стека (если он есть) и,
#  когда указан groups.json, пересобирает копии дашбордов для групп.
# =====================================================================
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL="/opt/ups-monitoring-native"
RESTART=1
GROUPS_CFG=""

info() { printf '   %s\n' "$*" >&2; }
ok()   { printf ' ✔ %s\n' "$*" >&2; }
warn() { printf ' ! %s\n' "$*" >&2; }
die()  { printf '\nerror: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dir) INSTALL="${2:?--dir требует путь}"; shift 2 ;;
    --groups) GROUPS_CFG="${2:?--groups требует путь}"; shift 2 ;;
    --no-restart) RESTART=0; shift ;;
    -h|--help) sed -n '2,25p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "неизвестный аргумент: $1 (см. --help)" ;;
  esac
done

[ -f "$SRC/run.sh" ] || die "рядом нет run.sh — запускайте из распакованного архива исходников"
[ -d "$INSTALL" ] || die "нет каталога установки: $INSTALL (укажите --dir)"

echo "==> Копирую файлы в $INSTALL" >&2

# Резервные копии: snmp.yml и prometheus.yml часто правят на месте (community,
# SNMP v3, параметры опроса), и обновление не должно терять эти правки молча.
stamp="$(date +%Y%m%d-%H%M%S)"
backup="$INSTALL/.backup-$stamp"
mkdir -p "$backup"

copied=0
for f in run.sh stop.sh status.sh prometheus.yml snmp.yml metric-map.rules.yml \
         README.md ROADMAP.md CHANGELOG.md .env.example; do
  if [ -f "$SRC/$f" ]; then
    if [ -f "$INSTALL/$f" ] && ! cmp -s "$SRC/$f" "$INSTALL/$f"; then
      cp -a "$INSTALL/$f" "$backup/$f"
    fi
    cp -a "$SRC/$f" "$INSTALL/$f"
    copied=$((copied + 1))
  fi
done

# Блок auths: из установленного snmp.yml (community, SNMP v3) переносится в
# новый файл целиком: репозиторий знает только public и пример v3, а рабочая
# учётка — локальная. Без этого обновление «включает» community public и все
# ИБП разом перестают отвечать.
preserve_snmp_auths() {
  local old="$backup/snmp.yml" new="$INSTALL/snmp.yml" auths
  [ -f "$old" ] || return 0
  auths="$(mktemp)"
  awk '
    /^auths:[[:space:]]*$/ { keep = 1 }
    /^modules:[[:space:]]*$/ { keep = 0 }
    keep { print }
  ' "$old" >"$auths"
  if [ ! -s "$auths" ]; then
    rm -f "$auths"
    return 0
  fi
  awk -v block_file="$auths" '
    BEGIN { while ((getline line < block_file) > 0) block = block line "\n"; close(block_file) }
    /^auths:[[:space:]]*$/ { printf "%s", block; skip = 1; next }
    /^modules:[[:space:]]*$/ { skip = 0 }
    !skip { print }
  ' "$new" >"$new.tmp" && mv -f "$new.tmp" "$new"
  rm -f "$auths"
  ok "snmp.yml: блок auths сохранён из установленного файла (community/SNMP v3)"
}

if [ -f "$backup/snmp.yml" ]; then
  preserve_snmp_auths
fi

if [ -f "$backup/prometheus.yml" ]; then
  warn "prometheus.yml отличался от репозитория — старая версия сохранена:"
  warn "  $backup/prometheus.yml"
fi
if [ -f "$backup/snmp.yml" ]; then
  info "прежний snmp.yml: $backup/snmp.yml"
fi

for d in grafana tools docs; do
  if [ -d "$SRC/$d" ]; then
    mkdir -p "$INSTALL/$d"
    cp -a "$SRC/$d/." "$INSTALL/$d/"
    copied=$((copied + 1))
  fi
done

for f in run.sh stop.sh status.sh; do
  [ -f "$INSTALL/$f" ] && chmod +x "$INSTALL/$f"
done
ok "обновлено файлов и каталогов: $copied"
info "сохранены: .env, targets.yml, targets-dc.json, bin/, data/"

if [ ! -f "$INSTALL/metric-map.rules.yml" ]; then
  warn "metric-map.rules.yml не скопирован — run.sh отключит правило приведения метрик"
fi

if [ "$RESTART" = 1 ]; then
  echo "==> Перезапуск стека" >&2
  if command -v systemctl >/dev/null 2>&1 \
     && systemctl list-unit-files ups-monitoring.service >/dev/null 2>&1; then
    systemctl restart ups-monitoring || die "не удалось перезапустить ups-monitoring"
    ok "стек перезапущен (snmp.yml и prometheus.yml читаются при старте)"
  else
    warn "юнит ups-monitoring не найден — перезапустите вручную:"
    warn "  $INSTALL/stop.sh && $INSTALL/run.sh"
  fi
else
  info "перезапуск пропущен (--no-restart): snmp.yml и prometheus.yml применятся после рестарта"
fi

if [ -n "$GROUPS_CFG" ]; then
  [ -f "$GROUPS_CFG" ] || die "нет файла $GROUPS_CFG"
  echo "==> Копии дашбордов для групп" >&2
  # После рестарта Grafana поднимается несколько секунд — ждём /api/health,
  # иначе grafana-groups.py не сможет авторизоваться и ничего не запишет.
  if [ "$RESTART" = 1 ] && command -v curl >/dev/null 2>&1; then
    port="$(sed -n 's/^GRAFANA_PORT=//p' "$INSTALL/.env" 2>/dev/null | head -n 1)"
    port="${port:-3000}"
    for _ in $(seq 1 30); do
      curl -fsS "http://127.0.0.1:$port/api/health" >/dev/null 2>&1 && break
      sleep 2
    done
  fi
  python3 "$INSTALL/tools/grafana-groups.py" --config "$GROUPS_CFG" --dir "$INSTALL" \
    || warn "grafana-groups.py завершился с ошибкой — запустите вручную, когда Grafana поднимется"
fi

echo >&2
ok "готово"
info "проверка: $INSTALL/status.sh"
