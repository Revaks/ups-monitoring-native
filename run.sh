#!/usr/bin/env bash
# =====================================================================
#  UPS Monitoring (native) — запуск стека
# =====================================================================
#  Поднимает snmp_exporter + Prometheus + Grafana обычными процессами
#  (без Docker). Бинарники скачиваются автоматически при первом запуске.
#
#  Запуск в фоне:        ./run.sh
#  Для systemd:          ./run.sh --foreground
#                        (супервизор: перезапускает упавшие сервисы и
#                         ждёт сигнала, пока его не остановят)
#  Проверка размеров:    ./run.sh --rotate-now   (обрезать логи и выйти)
#  Справка:              ./run.sh --help
#
#  Настройки читаются из файла .env рядом со скриптом (его создаёт install.sh):
#    GRAFANA_ADMIN_USER / GRAFANA_ADMIN_PASSWORD — доступ к Grafana
#    TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID       — уведомления (по умолчанию выкл.)
#    LISTEN_ADDR                                 — 0.0.0.0 (по умолчанию) или 127.0.0.1
#    SNMP_EXPORTER_PORT / PROMETHEUS_PORT / GRAFANA_PORT
#    RETENTION_TIME / RETENTION_SIZE             — сколько хранить историю
#    DATA_DIR / LOG_DIR                          — какие каталоги на каких дисках
#    LOG_MAX_SIZE / LOG_KEEP_PERCENT             — ротация логов по размеру
#  Подробности: docs/configuration.md
# =====================================================================
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

usage() {
  cat <<'EOF'
UPS Monitoring (native) — запуск стека snmp_exporter + Prometheus + Grafana

Использование:
  ./run.sh                 запустить всё в фоне (обычный режим)
  ./run.sh --foreground    запустить супервизором: держит процессы и заново
                           поднимает упавшие (так запускает systemd)
  ./run.sh --rotate-now    один раз обрезать разросшиеся логи и выйти
                           (пригодится из cron или systemd-таймера)
  ./run.sh --help          эта справка

Что делает:
  1. скачивает бинарники в bin/ (если их нет);
  2. подставляет секреты из .env в провижининг алертов;
  3. запускает snmp_exporter, Prometheus, Grafana;
  4. поднимает фоновый ротатор логов по размеру;
  5. проверяет, что каждый сервис отвечает по HTTP.

Настройки (из .env рядом со скриптом или переменными окружения):
  LISTEN_ADDR=127.0.0.1        слушать только локально (по умолчанию 0.0.0.0)
  SNMP_EXPORTER_PORT=9116      порт snmp_exporter (должен совпадать с prometheus.yml)
  PROMETHEUS_PORT=9090         порт Prometheus
  GRAFANA_PORT=3000            порт Grafana
  RETENTION_TIME=1y            сколько хранить историю Prometheus
  RETENTION_SIZE=               ограничение по объёму (например 10GB), пусто — нет

Каталоги и логи (каждый можно положить на свой диск):
  DATA_DIR=/mnt/disk1/ups-monitoring      история Prometheus, БД Grafana, pid-файлы
                                          (по умолчанию ./data)
  LOG_DIR=/mnt/disk2/ups-monitoring/logs  логи сервисов (по умолчанию — как DATA_DIR)
  LOG_MAX_SIZE=10M             предел размера одного лога; 0 — не ограничивать
  LOG_KEEP_PERCENT=10          сколько процентов хвоста оставить при обрезке
  LOG_CHECK_INTERVAL=10        как часто ротатор проверяет размеры, секунды
                               (минимум 5; реже — дешевле, но больше «перелёт»)

Остановить:  ./stop.sh        Состояние: ./status.sh
Документация: README.md и каталог docs/
EOF
}

FOREGROUND=0
ROTATE_MODE=""
while [ $# -gt 0 ]; do
  case "$1" in
    -f|--foreground) FOREGROUND=1 ;;
    --rotate-now)    ROTATE_MODE="now" ;;
    --rotate-daemon) ROTATE_MODE="daemon" ;;
    -h|--help)       usage; exit 0 ;;
    *) echo "неизвестный аргумент: $1   (справка: ./run.sh --help)" >&2; exit 2 ;;
  esac
  shift
done

# >>> install.sh: .env >>>
# Подхватываем настройки из .env (логин/пароль Grafana, токен Telegram и прочее).
# Так секреты не попадают в скрипты и конфиги, а Grafana получает их из окружения
# (провижининг grafana/provisioning/alerting/contact-points.yml).
if [ -r "$DIR/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$DIR/.env"
  set +a
fi
# <<< install.sh: .env <<<

BIN_DIR="$DIR/bin"
# Данные (история Prometheus, база Grafana, pid-файлы, сгенерированный конфиг) и
# логи можно разложить по разным дискам — каталоги задаются в .env:
#   DATA_DIR=/mnt/disk1/ups-monitoring      тяжёлая часть (история) и pid-файлы
#   LOG_DIR=/mnt/disk2/ups-monitoring/logs  логи (по умолчанию — как DATA_DIR)
# Каталоги создаются здесь тихо: если путь недоступен (диск не смонтирован),
# понятную ошибку выдаёт check_storage_dirs ниже.
DATA_DIR="${DATA_DIR:-$DIR/data}"
LOG_DIR="${LOG_DIR:-$DATA_DIR}"
mkdir -p "$BIN_DIR" "$DATA_DIR" "$LOG_DIR" 2>/dev/null || true

# --- версии бинарников (install.sh читает их отсюда) ---
SNMP_VER="0.26.0"
PROM_VER="3.1.0"
GF_VER="11.5.1"
ARCH="linux-amd64"

# --- настройки: значения по умолчанию, переопределяются .env/окружением ---
LISTEN_ADDR="${LISTEN_ADDR:-0.0.0.0}"
SNMP_EXPORTER_PORT="${SNMP_EXPORTER_PORT:-9116}"
PROMETHEUS_PORT="${PROMETHEUS_PORT:-9090}"
GRAFANA_PORT="${GRAFANA_PORT:-3000}"
RETENTION_TIME="${RETENTION_TIME:-1y}"
RETENTION_SIZE="${RETENTION_SIZE:-}"
RESTART_DELAY="${RESTART_DELAY:-5}"     # пауза перед перезапуском упавшего сервиса
# --- ротация логов по размеру (logrotate не нужен) ---
# Когда лог дорастает до LOG_MAX_SIZE, файл обрезается на месте: самая старая
# часть стирается, а хвост (последние LOG_KEEP_PERCENT % от предела) остаётся.
# Процессы пишут в лог через O_APPEND, поэтому после обрезки они продолжают
# писать в тот же файл — перезапуск не нужен. LOG_MAX_SIZE=0 выключает ротацию,
# LOG_KEEP_PERCENT=0 обнуляет файл целиком (хвост не сохраняется).
# Размер проверяется периодически, поэтому лог может перерасти предел на
# «скорость записи × пауза» (LOG_CHECK_INTERVAL) — на всякий случай это указано
# в docs/operations.md.
LOG_MAX_SIZE="${LOG_MAX_SIZE:-10M}"
LOG_KEEP_PERCENT="${LOG_KEEP_PERCENT:-10}"
LOG_CHECK_INTERVAL="${LOG_CHECK_INTERVAL:-10}"   # как часто фоновый ротатор смотрит размеры, сек
# Таймаут остановки живёт в stop.sh (--timeout, по умолчанию 20 с): run.sh его не
# передаёт, чтобы связка скриптов работала и со старыми версиями stop.sh.

SNMP_DIR="$BIN_DIR/snmp_exporter-$SNMP_VER.$ARCH"
PROM_DIR="$BIN_DIR/prometheus-$PROM_VER.$ARCH"
GF_DIR="$BIN_DIR/grafana-v$GF_VER"

# =====================================================================
#  Вспомогательные функции
# =====================================================================

warn() { printf '! %s\n' "$*" >&2; }
info() { printf '[i] %s\n' "$*"; }
step() { printf '[+] %s\n' "$*"; }

# =====================================================================
#  Каталоги и логи
# =====================================================================

# Понятная ошибка вместо «mkdir: cannot create directory», если путь недоступен.
ensure_dir() {  # $1 = каталог, $2 = что это
  local d="$1" what="$2"
  if ! mkdir -p "$d" 2>/dev/null; then
    warn "нет доступа к $what: $d"
    warn "  проверьте права и что диск смонтирован: findmnt -T $d"
    exit 1
  fi
  if [ ! -w "$d" ]; then
    warn "$what $d недоступен для записи"
    exit 1
  fi
}

# На каком диске (точке монтирования) лежит путь. По /proc/mounts, чтобы не
# зависеть от util-linux (mountpoint/findmnt есть не везде).
disk_for() {  # $1 = путь
  awk -v p="$1" '
    { mp=$2; gsub(/\\040/, " ", mp)
      if (mp != "" && index(p, mp) == 1 && length(mp) > length(best)) best = mp }
    END { print (best == "" ? "/" : best) }' /proc/mounts
}

# Типичная ошибка: /mnt/disk не смонтирован и данные молча пишутся на системный
# диск под точку монтирования. Предупреждаем, если вынесенный каталог оказался на /.
warn_if_root_disk() {  # $1 = путь, $2 = описание
  case "$1" in
    "$DIR"*) return 0 ;;                     # внутри каталога установки — норма
  esac
  if [ "$(disk_for "$1")" = "/" ]; then
    warn "$2 $1 на системном диске (/): если он должен лежать на отдельном диске,"
    warn "  проверьте, что диск смонтирован (findmnt -T $1)"
  fi
}

check_storage_dirs() {
  ensure_dir "$DATA_DIR" "каталог данных"
  ensure_dir "$LOG_DIR" "каталог логов"
  warn_if_root_disk "$DATA_DIR" "каталог данных"
  warn_if_root_disk "$LOG_DIR" "каталог логов"
}

# Размер в байтах из «10M», «512K», «1G» или просто числа (0 — выключить).
parse_size() {  # $1 = размер
  local v="${1:-}" n unit
  n="${v%[kKmMgG]*}"
  unit="${v#"$n"}"
  case "$n" in ''|*[!0-9]*) printf '0'; return 0 ;; esac
  case "$unit" in
    '')            printf '%s' "$n" ;;
    [kK]|[kK][bB]) printf '%s' "$((n * 1024))" ;;
    [mM]|[mM][bB]) printf '%s' "$((n * 1024 * 1024))" ;;
    [gG]|[gG][bB]) printf '%s' "$((n * 1024 * 1024 * 1024))" ;;
    *)             printf '0' ;;
  esac
}

init_log_policy() {
  LOG_MAX_SIZE_BYTES="$(parse_size "$LOG_MAX_SIZE")"
  case "$LOG_KEEP_PERCENT" in
    ''|*[!0-9]*) warn "LOG_KEEP_PERCENT='$LOG_KEEP_PERCENT' — не число, беру 10"; LOG_KEEP_PERCENT=10 ;;
  esac
  if [ "$LOG_KEEP_PERCENT" -gt 90 ]; then
    warn "LOG_KEEP_PERCENT=$LOG_KEEP_PERCENT — больше 90% смысла нет, беру 90"
    LOG_KEEP_PERCENT=90
  fi
  case "$LOG_CHECK_INTERVAL" in
    ''|*[!0-9]*) warn "LOG_CHECK_INTERVAL='$LOG_CHECK_INTERVAL' — не число, беру 10"; LOG_CHECK_INTERVAL=10 ;;
  esac
  if [ "$LOG_CHECK_INTERVAL" -lt 5 ]; then
    warn "LOG_CHECK_INTERVAL=$LOG_CHECK_INTERVAL — минимум 5 секунд, беру 5"
    LOG_CHECK_INTERVAL=5
  fi
  if [ "$LOG_MAX_SIZE" != "0" ] && [ "$LOG_MAX_SIZE_BYTES" = 0 ]; then
    warn "LOG_MAX_SIZE='$LOG_MAX_SIZE' не разобран (примеры: 10M, 512K, 0) — ротация выключена"
  fi
  if [ "$LOG_MAX_SIZE_BYTES" -gt 0 ]; then
    info "Ротация логов: до $LOG_MAX_SIZE на файл, хвост ${LOG_KEEP_PERCENT}%, проверка каждые ${LOG_CHECK_INTERVAL}s, каталог $LOG_DIR"
  else
    info "Ротация логов выключена (LOG_MAX_SIZE=0) — логи в $LOG_DIR растут без ограничения"
  fi
}

log_size() {  # $1 = файл -> байты
  local n
  n="$(stat -c %s "$1" 2>/dev/null || true)"
  case "$n" in ''|*[!0-9]*) n="$(wc -c <"$1" 2>/dev/null || echo 0)" ;; esac
  printf '%s' "${n:-0}"
}

# Ротация одного лога по размеру: файл обрезается на месте и в нём остаётся
# хвост (LOG_KEEP_PERCENT % от LOG_MAX_SIZE) — самое старое стирается, свежие
# записи и контекст сохраняются. Файл именно обнуляется и дописывается, а не
# переименовывается: процессы держат его открытым с O_APPEND (run.sh открывает
# логи через >>), поэтому они продолжат писать в тот же файл — перезапуск
# сервиса не нужен (тот же приём, что у logrotate с copytruncate).
rotate_log() {  # $1 = файл лога
  local f="$1" size tail_bytes keep_from tmp tmp2 note="" new_size
  [ -f "$f" ] || return 0
  [ "${LOG_MAX_SIZE_BYTES:-0}" -gt 0 ] || return 0
  size="$(log_size "$f")"
  [ "$size" -ge "$LOG_MAX_SIZE_BYTES" ] 2>/dev/null || return 0

  tail_bytes=$(( LOG_MAX_SIZE_BYTES * LOG_KEEP_PERCENT / 100 ))
  # Хвост не меньше файла — резать нечего (например, LOG_KEEP_PERCENT=90 и
  # файл только-только перешагнул предел).
  [ "$tail_bytes" -lt "$size" ] || return 0

  tmp="$(mktemp "$LOG_DIR/.rotate.XXXXXX" 2>/dev/null)" || {
    warn "не удалось создать временный файл в $LOG_DIR — лог ${f##*/} не обрезан"
    return 1
  }
  tmp2="$tmp.new"

  if [ "$tail_bytes" -gt 0 ]; then
    tail -c "$tail_bytes" "$f" >"$tmp" 2>/dev/null || true
    # Если хвост начинается в середине строки, первая строка неполная:
    # в логе от неё всё равно нет смысла, поэтому выбрасываем.
    keep_from=$((size - tail_bytes))
    if [ "$keep_from" -gt 0 ] && [ "$(dd if="$f" bs=1 skip=$((keep_from - 1)) count=1 2>/dev/null | od -An -tu1 | tr -d ' \n')" != "10" ]; then
      if [ -s "$tmp" ] && sed '1d' "$tmp" >"$tmp2" 2>/dev/null; then
        mv -f "$tmp2" "$tmp"
        note=" (неполная первая строка отброшена)"
      fi
    fi
  fi

  # Обнуляем лог на месте. Момент между обнулением и дописыванием хвоста
  # короткий: писатель успеет дописать строку в начало — она просто окажется
  # не первой. Ничего не теряется: писатели используют O_APPEND.
  : >"$f" 2>/dev/null || { rm -f "$tmp" "$tmp2"; warn "не удалось обрезать $f"; return 1; }
  if [ -s "$tmp" ]; then
    cat "$tmp" >>"$f" 2>/dev/null || warn "хвост лога $f записан не полностью"
  fi
  rm -f "$tmp" "$tmp2"
  new_size="$(log_size "$f")"
  if [ "$new_size" -lt 1024 ]; then
    info "лог ${f##*/} обрезан: $((size / 1024))K -> ${new_size} байт${note}"
  else
    info "лог ${f##*/} обрезан: $((size / 1024))K -> $((new_size / 1024))K${note}"
  fi
  return 0
}

# Логи сервисов (LOG_DIR/*.log) и внутренние логи Grafana (LOG_DIR/grafana/*.log,
# если Grafana пишет в файлы, а не только в stdout).
rotate_logs() {
  local f
  for f in "$LOG_DIR"/*.log "$LOG_DIR"/*/*.log; do
    [ -f "$f" ] || continue
    rotate_log "$f"
  done
}

# --- фоновый ротатор -----------------------------------------------------
# Ротацию нужно делать, пока стек работает, а не только при запуске: обычный
# запуск (./run.sh без --foreground) сразу завершается. Поэтому run.sh поднимает
# отдельный процесс `run.sh --rotate-daemon`, который раз в LOG_CHECK_INTERVAL
# секунд обрезает разросшиеся логи. Процесс не зависит от systemd и работает
# при любом способе запуска; его останавливает stop.sh.
#
# Свой pid ротатор пишет в LOG_DIR/rotate.pid — рядом с логами, которыми он
# управляет. Так он находится даже если DATA_DIR перенесли на другой диск:
# иначе после смены DATA_DIR старый ротатор остался бы жив и новый run.sh поднял
# бы второй (а pid-файлы сервисов — в DATA_DIR, они относятся к DATA_DIR).
rotator_pidfile() { printf '%s' "$LOG_DIR/rotate.pid"; }

rotator_alive() {
  local pidfile pid line
  pidfile="$(rotator_pidfile)"
  pid="$(cat "$pidfile" 2>/dev/null || true)"
  [ -n "$pid" ] || return 1
  process_alive "$pid" || return 1
  # Не убить чужой процесс с переиспользованным PID: сверяем командную строку.
  if [ -r "/proc/$pid/cmdline" ]; then
    line="$(tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null || true)"
    case "$line" in
      *rotate-daemon*) return 0 ;;
      *) return 1 ;;
    esac
  fi
  return 0
}

start_log_rotator() {
  local pidfile
  pidfile="$(rotator_pidfile)"
  [ "${LOG_MAX_SIZE_BYTES:-0}" -gt 0 ] || return 0
  if rotator_alive; then
    info "ротатор логов уже работает (pid $(cat "$pidfile" 2>/dev/null || true))"
    return 0
  fi
  rm -f "$pidfile"
  nohup "$DIR/run.sh" --rotate-daemon >/dev/null 2>&1 &
  echo $! >"$pidfile"
  info "ротатор логов запущен (pid $!): проверка размеров каждые ${LOG_CHECK_INTERVAL}s"
}

# Живой ли процесс и тот ли это процесс (защита от переиспользования PID).
# Порядок проверки важен: если сервисы запущены от root, а скрипт запущен
# обычным пользователем, kill -0 вернёт «нет прав» — хотя процесс работает.
# Поэтому сначала смотрим /proc (доступен всем), а kill -0 оставляем как
# запасной вариант для систем без procfs.
process_alive() {  # $1=pid $2=ожидаемое имя процесса (необязательно)
  local pid="$1" want="${2:-}" comm=""
  [ -n "$pid" ] || return 1
  if [ -r "/proc/$pid/comm" ]; then
    comm="$(cat "/proc/$pid/comm" 2>/dev/null || true)"
    if [ -n "$want" ] && [ -n "$comm" ] && [ "${comm%%:*}" != "$want" ]; then
      return 1                       # PID переиспользован другим процессом
    fi
    return 0
  fi
  kill -0 "$pid" 2>/dev/null
}

# Ждём, пока сервис начнёт отвечать по HTTP.
wait_http() {  # $1=url $2=имя $3=таймаут в секундах
  local url="$1" name="$2" timeout="$3" i=0
  while [ "$i" -lt "$timeout" ]; do
    if curl -fsS -o /dev/null --max-time 3 "$url" 2>/dev/null; then
      printf '    %-14s отвечает\n' "$name"
      return 0
    fi
    sleep 1
    i=$((i + 1))
  done
  printf '    %-14s НЕ отвечает (>%ss)\n' "$name" "$timeout" >&2
  return 1
}

check_ports_busy() {  # предупреждаем, если порты заняты чужими процессами
  local port slot busy=0
  if ! command -v ss >/dev/null 2>&1; then return 0; fi
  # если жив хоть один наш процесс — порты заняты нами, это нормально
  while IFS= read -r slot; do
    if process_alive "$(read_pid "$slot")" "$(service_comm "$slot")"; then busy=1; break; fi
  done <<EOF
$(service_list)
EOF
  [ "$busy" = 0 ] || return 0
  while IFS= read -r port; do
    if ss -ltn 2>/dev/null | awk 'NR>1 {print $4}' | grep -qE "[:.]${port}\$"; then
      warn "порт $port занят другим процессом — сервис на нём не поднимется"
    fi
  done <<EOF
$(all_ports)
EOF
}

read_pid() {  # $1=имя сервиса
  cat "$DATA_DIR/$1.pid" 2>/dev/null || true
}

# =====================================================================
#  Шардинг опроса: SNMP_SHARDS процессов snmp_exporter
# =====================================================================
# Один экспортёр справляется с пулом до сотен устройств. Если устройств
# больше (или опрос не успевает за интервал), экспортёры можно размножить:
# Prometheus раскладывает ИБП по шардам правилом hashmod — распределение
# детерминированное (устройство всегда попадает в свой шард), поэтому
# история не «прыгает». Подробности и расчёт — docs/scaling.md.

SNMP_SHARDS="${SNMP_SHARDS:-1}"
case "$SNMP_SHARDS" in
  ''|*[!0-9]*)
    warn "SNMP_SHARDS='$SNMP_SHARDS' — не число, беру 1"
    SNMP_SHARDS=1 ;;
esac
if [ "$SNMP_SHARDS" -lt 1 ]; then SNMP_SHARDS=1; fi
if [ "$SNMP_SHARDS" -gt 8 ]; then
  warn "SNMP_SHARDS=$SNMP_SHARDS — максимум 8, беру 8"
  SNMP_SHARDS=8
fi

# Порт шарда с номером $1 (нумерация с нуля).
shard_port() { printf '%s' "$((SNMP_EXPORTER_PORT + $1))"; }

# Все порты стека — для проверки занятости.
all_ports() {
  local i
  for i in $(seq 0 $((SNMP_SHARDS - 1))); do shard_port "$i"; printf '\n'; done
  printf '%s\n%s\n' "$PROMETHEUS_PORT" "$GRAFANA_PORT"
}

# Слоты сервисов: snmp_exporter, snmp_exporter-1, ... prometheus, grafana.
service_list() {
  local i
  printf 'snmp_exporter\n'
  i=1
  while [ "$i" -lt "$SNMP_SHARDS" ]; do
    printf 'snmp_exporter-%s\n' "$i"
    i=$((i + 1))
  done
  printf 'prometheus\ngrafana\n'
}

# Имя процесса (comm в /proc) для слота: у всех шардов это snmp_exporter.
service_comm() {  # $1 = слот
  case "$1" in
    snmp_exporter*) printf 'snmp_exporter' ;;
    prometheus)     printf 'prometheus' ;;
    grafana)        printf 'grafana' ;;
    *)              printf '%s' "$1" ;;
  esac
}

# Номер шарда по имени слота: snmp_exporter -> 0, snmp_exporter-2 -> 2.
shard_index() {  # $1 = слот
  case "$1" in
    snmp_exporter)   printf '0' ;;
    snmp_exporter-*) printf '%s' "${1#snmp_exporter-}" ;;
    *)               printf '0' ;;
  esac
}

# Куда Prometheus ходит за метриками: 127.0.0.1, если экспортёр слушает
# 0.0.0.0 (обычный случай), иначе — конкретный адрес из LISTEN_ADDR.
exporter_host() {
  if [ "$LISTEN_ADDR" = "0.0.0.0" ]; then printf '127.0.0.1'; else printf '%s' "$LISTEN_ADDR"; fi
}

# Рабочая копия конфига Prometheus: в блок между маркерами подставляется
# один адрес экспортёра (SNMP_SHARDS=1) или правила hashmod (SNMP_SHARDS>1).
# Исходник — prometheus.yml в каталоге проекта, правки в нём сохраняются.
PROM_CONFIG="$DATA_DIR/prometheus.yml"

render_prometheus_config() {
  local src="$DIR/prometheus.yml" dst="$PROM_CONFIG" host
  host="$(exporter_host)"
  if [ ! -f "$src" ]; then
    warn "нет $src — Prometheus не запустится"
    return 1
  fi
  if ! grep -q '>>> sharding' "$src"; then
    warn "в prometheus.yml нет блока шардинга (маркеров) — беру файл как есть"
    warn "  шардинг работать не будет: обновите prometheus.yml из репозитория"
    cp -f "$src" "$dst" 2>/dev/null || return 1
    return 0
  fi

  awk -v host="$host" -v base="$SNMP_EXPORTER_PORT" -v n="$SNMP_SHARDS" -v dir="$DIR" '
    # Абсолютные пути к файлам, которые читает Prometheus: рабочая копия
    # конфига лежит в data/, а Prometheus считает относительные пути от
    # каталога конфига.
    function fix(   q, out, i, k, name, pat) {
      q = sprintf("%c", 39)
      out = ""
      split("targets.yml targets-dc.json metric-map.rules.yml", names, " ")
      for (k = 1; k <= 3; k++) {
        name = names[k]
        pat = q name q
        while ((i = index($0, pat)) > 0) {      # без gsub: не нужно экранировать
          out = out substr($0, 1, i - 1) q dir "/" name q
          $0 = substr($0, i + length(pat))
        }
      }
      return out $0
    }
    function gen(   i, q) {
      q = sprintf("%c", 39)                    # одинарная кавычка для regex
      print "      # >>> сгенерировано run.sh: SNMP_SHARDS = " n " >>>"
      if (n > 1) {
        print "      - source_labels: [__address__]"
        print "        target_label: __tmp_shard"
        print "        action: hashmod"
        print "        modulus: " n
        for (i = 0; i < n; i++) {
          print "      - source_labels: [__tmp_shard]"
          print "        regex: " q i q
          print "        replacement: " host ":" (base + i)
          print "        target_label: __address__"
        }
      } else {
        print "      - target_label: __address__"
        print "        replacement: " host ":" base
      }
      print "      # <<< сгенерировано run.sh <<<"
    }
    />>> sharding/ { print; gen(); skip = 1; next }
    /<<< sharding/ { skip = 0; print; next }
    !skip { print fix() }
  ' "$src" >"$dst" || return 1

  [ -s "$dst" ] || { warn "не удалось собрать $dst"; return 1; }

  # prometheus.yml ссылается на metric-map.rules.yml. Если файла нет (обновили
  # только конфиг, не скопировав правила), Prometheus не запустится — убираем
  # ссылку и предупреждаем вместо молчаливого отказа.
  if [ ! -f "$DIR/metric-map.rules.yml" ]; then
    warn "нет $DIR/metric-map.rules.yml — правило приведения метрик отключено"
    warn "  (обновите файлы стека из репозитория: install.sh или git pull)"
    grep -v -e '^rule_files:$' -e 'metric-map\.rules\.yml' "$dst" >"$dst.tmp" \
      && mv -f "$dst.tmp" "$dst"
  fi
  return 0
}

# =====================================================================
#  Каталоги данных и логов + режимы ротации
# =====================================================================

# Внутренние режимы ротации работают без запуска стека (и без скачивания
# бинарников), поэтому выполняются здесь, до всех тяжёлых шагов:
#   --rotate-now    — один раз обрезать логи и выйти (cron/systemd timer);
#   --rotate-daemon — фоновый цикл, который поднимает start_log_rotator().
if [ "$ROTATE_MODE" = "now" ] || [ "$ROTATE_MODE" = "daemon" ]; then
  check_storage_dirs
  init_log_policy
  if [ "$ROTATE_MODE" = "now" ]; then
    rotate_logs
    exit 0
  fi
  # Ротация выключена — ротатору нечего делать, не оставляем висящий процесс.
  if [ "$LOG_MAX_SIZE_BYTES" -le 0 ]; then
    info "LOG_MAX_SIZE=0: ротация выключена, ротатор не нужен"
    exit 0
  fi
  echo $$ >"$(rotator_pidfile)"
  # shellcheck disable=SC2317
  on_rotate_signal() {
    rm -f "$(rotator_pidfile)"
    exit 0
  }
  trap on_rotate_signal TERM INT
  while :; do
    rotate_logs
    sleep "$LOG_CHECK_INTERVAL"
  done
fi

check_storage_dirs
init_log_policy

# =====================================================================
#  Бинарники
# =====================================================================

step "Проверяю бинарники..."

if [ ! -x "$SNMP_DIR/snmp_exporter" ]; then
  echo "    скачиваю snmp_exporter v$SNMP_VER..."
  curl -fsSL --retry 3 "https://github.com/prometheus/snmp_exporter/releases/download/v$SNMP_VER/snmp_exporter-$SNMP_VER.$ARCH.tar.gz" -o "$DATA_DIR/.snmp_exporter.tar.gz"
  tar -xzf "$DATA_DIR/.snmp_exporter.tar.gz" -C "$BIN_DIR"
  rm -f "$DATA_DIR/.snmp_exporter.tar.gz"
fi

if [ ! -x "$PROM_DIR/prometheus" ]; then
  echo "    скачиваю prometheus v$PROM_VER..."
  curl -fsSL --retry 3 "https://github.com/prometheus/prometheus/releases/download/v$PROM_VER/prometheus-$PROM_VER.$ARCH.tar.gz" -o "$DATA_DIR/.prometheus.tar.gz"
  tar -xzf "$DATA_DIR/.prometheus.tar.gz" -C "$BIN_DIR"
  rm -f "$DATA_DIR/.prometheus.tar.gz"
fi

if [ ! -x "$GF_DIR/bin/grafana" ]; then
  echo "    скачиваю grafana v$GF_VER..."
  curl -fsSL --retry 3 "https://dl.grafana.com/oss/release/grafana-$GF_VER.$ARCH.tar.gz" -o "$DATA_DIR/.grafana.tar.gz"
  tar -xzf "$DATA_DIR/.grafana.tar.gz" -C "$BIN_DIR"
  rm -f "$DATA_DIR/.grafana.tar.gz"
fi

# =====================================================================
#  Проверки конфигов
# =====================================================================

# Рабочая конфигурация Prometheus собирается из prometheus.yml: в блок между
# маркерами подставляется адрес экспортёра (и правила шардинга, если нужно).
if render_prometheus_config; then
  if [ "$SNMP_SHARDS" = 1 ]; then
    info "конфиг Prometheus: $PROM_CONFIG (snmp_exporter $(exporter_host):$(shard_port 0))"
  else
    info "конфиг Prometheus: $PROM_CONFIG (шардов: $SNMP_SHARDS, порты $(shard_port 0)-$(shard_port $((SNMP_SHARDS - 1))))"
  fi
else
  warn "не удалось собрать $PROM_CONFIG — Prometheus будет запущен с $DIR/prometheus.yml"
  PROM_CONFIG="$DIR/prometheus.yml"
fi

# =====================================================================
#  Уведомления об алертах: по умолчанию выключены
# =====================================================================
# Правила (rules.yml) подключены всегда — они считаются и видны в Grafana.
# А контакт-поинт и политика уведомлений создаются только тогда, когда в .env
# заданы TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID: шаблоны *.yml.tpl превращаются
# в рабочие файлы подстановкой текстом (почему не ${VAR} — см. шаблон).
ALERTS_NOTIFICATIONS=0

render_alerting_template() {  # $1=шаблон $2=результат $3=токен $4=chat id
  local line
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line//@@TELEGRAM_BOT_TOKEN@@/$3}"
    line="${line//@@TELEGRAM_CHAT_ID@@/$4}"
    printf '%s\n' "$line"
  done <"$1" >"$2"
}

# Удаляет только файлы, созданные этим скриптом: если contact-points.yml
# написан вручную, он не трогается.
drop_generated_alerting_file() {
  local f="$1"
  [ -f "$f" ] || return 0
  if head -n 5 "$f" 2>/dev/null | grep -q 'Сгенерировано run.sh'; then
    rm -f "$f"
  else
    warn "$f создан вручную — оставляю как есть"
  fi
}

setup_alerts_notifications() {
  local dir="$DIR/grafana/provisioning/alerting"
  local token="${TELEGRAM_BOT_TOKEN:-}" chat="${TELEGRAM_CHAT_ID:-}"

  if [ ! -f "$dir/contact-points.yml.tpl" ] || [ ! -f "$dir/policies.yml.tpl" ]; then
    warn "шаблоны уведомлений не найдены в $dir — уведомления не настраиваются"
    return 0
  fi

  if [ -n "$token" ] && [ -n "$chat" ]; then
    if render_alerting_template "$dir/contact-points.yml.tpl" "$dir/contact-points.yml" "$token" "$chat" \
       && render_alerting_template "$dir/policies.yml.tpl" "$dir/policies.yml" "$token" "$chat"; then
      ALERTS_NOTIFICATIONS=1
      step "Уведомления: Telegram включён"
    else
      warn "не удалось создать файлы уведомлений — правила останутся без рассылки"
      ALERTS_NOTIFICATIONS=0
    fi
    return 0
  fi

  # Значения не заданы — режим по умолчанию: без уведомлений.
  drop_generated_alerting_file "$dir/contact-points.yml"
  drop_generated_alerting_file "$dir/policies.yml"
  info "уведомления выключены (по умолчанию): алерты видны в Grafana -> Alerting"
  info "  включить: TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в $DIR/.env (docs/alerts.md)"
}

# =====================================================================
#  Окружение Grafana
# =====================================================================

export DASHBOARDS_PATH="$DIR/grafana/dashboards"
export GF_PATHS_DATA="$DATA_DIR/grafana"
export GF_PATHS_PROVISIONING="$DIR/grafana/provisioning"
# Свои файловые логи Grafana кладём рядом с остальными логами (на тот же диск),
# а по умолчанию оставляем режим console: всё, что Grafana пишет, и так попадает
# в LOG_DIR/grafana.log через перенаправление при запуске — второй файл на том
# же диске не нужен (переопределяется GF_LOG_MODE=console file в .env).
export GF_PATHS_LOGS="$LOG_DIR/grafana"
export GF_LOG_MODE="${GF_LOG_MODE:-console}"
mkdir -p "$GF_PATHS_LOGS" 2>/dev/null || true
export GF_SECURITY_ADMIN_USER="${GRAFANA_ADMIN_USER:-admin}"
export GF_SECURITY_ADMIN_PASSWORD="${GRAFANA_ADMIN_PASSWORD:-admin}"
export GF_USERS_ALLOW_SIGN_UP=false
export GF_SERVER_HTTP_ADDR="$LISTEN_ADDR"
export GF_SERVER_HTTP_PORT="$GRAFANA_PORT"

# =====================================================================
#  Запуск и остановка сервисов
# =====================================================================

start_snmp_exporter() {  # $1 = слот: snmp_exporter | snmp_exporter-N
  local slot="${1:-snmp_exporter}"
  local port pidfile logfile
  port="$(shard_port "$(shard_index "$slot")")"
  pidfile="$DATA_DIR/$slot.pid"
  logfile="$LOG_DIR/$slot.log"
  nohup "$SNMP_DIR/snmp_exporter" \
    --config.file="$DIR/snmp.yml" \
    --config.expand-environment-variables \
    --web.listen-address="${LISTEN_ADDR}:${port}" \
    >>"$logfile" 2>&1 &
  echo $! >"$pidfile"
}

start_prometheus() {
  local args=(
    "--config.file=$PROM_CONFIG"
    "--storage.tsdb.path=$DATA_DIR/prometheus"
    "--web.listen-address=${LISTEN_ADDR}:${PROMETHEUS_PORT}"
    "--storage.tsdb.retention.time=$RETENTION_TIME"
  )
  [ -n "$RETENTION_SIZE" ] && args+=("--storage.tsdb.retention.size=$RETENTION_SIZE")
  nohup "$PROM_DIR/prometheus" "${args[@]}" >>"$LOG_DIR/prometheus.log" 2>&1 &
  echo $! >"$DATA_DIR/prometheus.pid"
}

start_grafana() {
  nohup "$GF_DIR/bin/grafana" server --homepath="$GF_DIR" >>"$LOG_DIR/grafana.log" 2>&1 &
  echo $! >"$DATA_DIR/grafana.pid"
}

start_service() {  # $1 = слот сервиса
  local idx
  case "$1" in
    snmp_exporter|snmp_exporter-*)
      idx="$(shard_index "$1")"
      step "Запускаю snmp_exporter #$idx (${LISTEN_ADDR}:$(shard_port "$idx"))..."
      start_snmp_exporter "$1" ;;
    prometheus) step "Запускаю Prometheus (${LISTEN_ADDR}:${PROMETHEUS_PORT})..."; start_prometheus ;;
    grafana)    step "Запускаю Grafana (${LISTEN_ADDR}:${GRAFANA_PORT})..."; start_grafana ;;
    *) warn "неизвестный сервис: $1"; return 1 ;;
  esac
}

health_check() {
  local fails=0 slot idx=0
  step "Проверяю, что сервисы отвечают"
  if [ "$SNMP_SHARDS" = 1 ]; then
    wait_http "http://127.0.0.1:$(shard_port 0)/" "snmp_exporter" 20 || fails=$((fails + 1))
  else
    while IFS= read -r slot; do
      case "$slot" in
        snmp_exporter*)
          wait_http "http://127.0.0.1:$(shard_port "$(shard_index "$slot")")/" \
                    "snmp_exporter #$idx" 20 || fails=$((fails + 1))
          idx=$((idx + 1)) ;;
      esac
    done <<EOF
$(service_list)
EOF
  fi
  wait_http "http://127.0.0.1:${PROMETHEUS_PORT}/-/healthy" "Prometheus" 40 || fails=$((fails + 1))
  wait_http "http://127.0.0.1:${GRAFANA_PORT}/api/health" "Grafana" 60 || fails=$((fails + 1))
  if [ "$fails" -gt 0 ]; then
    warn "часть сервисов не поднялась. Посмотрите логи:"
    warn "  tail -n 30 $LOG_DIR/*.log"
    warn "  занятые порты: ss -ltnp | grep -E ':($(all_ports | tr '
' '|' | sed 's/|$//'))\$'"
    return 1
  fi
  return 0
}

print_summary() {
  echo
  echo "Готово:"
  printf '  Grafana        http://%s:%s   (логин/пароль из .env: %s)\n' \
    "$(host_addr)" "$GRAFANA_PORT" "${GRAFANA_ADMIN_USER:-admin}"
  printf '  Prometheus     http://%s:%s\n' "$(host_addr)" "$PROMETHEUS_PORT"
  printf '  snmp_exporter  http://%s:%s\n' "$(host_addr)" "$SNMP_EXPORTER_PORT"
  if [ "$SNMP_SHARDS" != 1 ]; then
    printf '                 шардов: %s (порты %s-%s), ИБП делятся автоматически (hashmod)\n' \
      "$SNMP_SHARDS" "$(shard_port 0)" "$(shard_port $((SNMP_SHARDS - 1)))"
  fi
  echo
  echo "  Дашборды:   Grafana -> «ИБП — обзор», «ИБП — монитор», «ИБП — серверная»,"
  echo "              «ИБП — серверная и объекты» (совмещённый: слева плитки серверной,"
  echo "              справа — остальные объекты)"
  echo "              «ИБП — стойки ЦОД» — стойки серверной: русские названия, заряд и нагрузка %,"
  echo "                              справа — сводка по площадке (ИБП из targets.yml)"
  echo "              монитор для большого экрана: кнопки «Монитор» в шапке обзора"
  echo "              серверная (ЦОД): ИБП из $DIR/targets-dc.json, плитки для настенного экрана"
  echo "  Алерты:     Grafana -> Alerting -> Alert rules (папка UPS)"
  if [ "$ALERTS_NOTIFICATIONS" = 1 ]; then
    echo "              уведомления: Telegram включён"
  else
    echo "              уведомления: выключены (по умолчанию), только интерфейс"
  fi
  echo "  История:    хранится $RETENTION_TIME${RETENTION_SIZE:+ (не больше $RETENTION_SIZE)}"
  echo "  Логи:       $LOG_DIR/*.log"
  if [ "$LOG_MAX_SIZE_BYTES" -gt 0 ]; then
    echo "              ротация: до $LOG_MAX_SIZE на файл, хвост ${LOG_KEEP_PERCENT}% (проверка каждые ${LOG_CHECK_INTERVAL}s)"
  else
    echo "              ротация выключена (LOG_MAX_SIZE=0)"
  fi
  if [ "$LOG_DIR" != "$DATA_DIR" ]; then
    echo "  Данные:     $DATA_DIR (история Prometheus, БД Grafana)"
  fi
  echo "  Остановить: $DIR/stop.sh"
  echo "  Проверить:  $DIR/status.sh"
}

host_addr() {
  if [ "$LISTEN_ADDR" = "0.0.0.0" ]; then printf 'localhost'; else printf '%s' "$LISTEN_ADDR"; fi
}

# =====================================================================
#  main
# =====================================================================

setup_alerts_notifications

check_ports_busy

# Второй супервизор не нужен: он начал бы дублировать сервисы и драться за порты.
if [ "$FOREGROUND" = 1 ]; then
  existing="$(cat "$DATA_DIR/run.pid" 2>/dev/null || true)"
  if [ -n "$existing" ] && kill -0 "$existing" 2>/dev/null; then
    line=""
    [ -r "/proc/$existing/cmdline" ] && line="$(tr '\0' ' ' <"/proc/$existing/cmdline" 2>/dev/null || true)"
    case "$line" in
      *run.sh*|"")
        warn "супервизор уже работает (pid $existing) — второй запуск не нужен"
        warn "  состояние: $DIR/status.sh, остановить: $DIR/stop.sh"
        exit 1 ;;
    esac
  fi
  rm -f "$DATA_DIR/run.pid"
fi

# Останавливаем то, что осталось от прошлого запуска (аккуратно, с ожиданием).
if [ -x "$DIR/stop.sh" ]; then
  "$DIR/stop.sh" --quiet >/dev/null 2>&1 || true
fi

# Ротатор логов поднимаем после остановки старого стека (stop.sh гасит и его).
start_log_rotator

if [ "$FOREGROUND" = 1 ]; then
  # Режим супервизора: процессы наши дети, упавшие перезапускаем,
  # по SIGTERM/SIGINT аккуратно останавливаем всё и выходим.
  # Свой pid пишем в data/run.pid, чтобы stop.sh остановил и супервизор
  # (иначе он поднял бы сервисы заново через RESTART_DELAY секунд).
  echo $$ >"$DATA_DIR/run.pid"
  # shellcheck disable=SC2317
  on_signal() {
    echo
    info "получен сигнал остановки — завершаю сервисы..."
    rm -f "$DATA_DIR/run.pid"
    "$DIR/stop.sh" >/dev/null 2>&1 || true
    exit 0
  }
  trap on_signal TERM INT

  while IFS= read -r svc; do start_service "$svc"; done <<EOF
$(service_list)
EOF
  health_check || warn "сервисы не поднялись — работаю дальше, перезапущу при падении"

  while :; do
    wait -n || true
    while IFS= read -r svc; do
      pid="$(read_pid "$svc")"
      if ! process_alive "$pid" "$(service_comm "$svc")"; then
        warn "$svc остановился (pid ${pid:-нет}) — перезапускаю через ${RESTART_DELAY}s"
        sleep "$RESTART_DELAY"
        start_service "$svc"
      fi
    done <<EOF
$(service_list)
EOF
  done
fi

# Обычный режим: запускаем и выходим, процессы остаются работать в фоне.
while IFS= read -r svc; do start_service "$svc"; done <<EOF
$(service_list)
EOF

if health_check; then
  print_summary
else
  print_summary
  exit 1
fi
