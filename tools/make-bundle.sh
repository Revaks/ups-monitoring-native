#!/usr/bin/env bash
# =====================================================================
#  make-bundle.sh — офлайн-пакет стека для установки без интернета.
#
#  Собирает tar с файлами репозитория (git archive от текущего коммита)
#  и каталогом pkg/, в котором лежат архивы snmp_exporter, Prometheus
#  и Grafana тех версий, что записаны в run.sh, плюс файлы
#  <архив>.sha256 с контрольными суммами. На сервере достаточно
#  распаковать пакет и запустить install.sh: он сам увидит pkg/ рядом
#  с собой и из интернета ничего не скачает.
#
#  Интернет нужен только на машине сборки; на сервере — не нужен.
#
#  Запуск:
#    ./tools/make-bundle.sh                      # linux-amd64 -> dist/
#    ./tools/make-bundle.sh --arch linux-arm64   # другая архитектура
#    ./tools/make-bundle.sh -o /tmp/bundles      # свой каталог вывода
#
#  Перенос на сервер:
#    scp ups-monitoring-native-offline-*.tar admin@server:/tmp/
#    ssh admin@server 'tar -xf /tmp/ups-monitoring-native-offline-*.tar -C /tmp
#                      && sudo /tmp/ups-monitoring-native-offline-*/install.sh -y'
# =====================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ARCH="linux-amd64"
OUT_DIR="$REPO_ROOT/dist"

info() { printf '   %s\n' "$*" >&2; }
ok()   { printf ' ✔ %s\n' "$*" >&2; }
warn() { printf ' ! %s\n' "$*" >&2; }
die()  { printf '\nerror: %s\n' "$*" >&2; exit 1; }
step() { printf '\n==> %s\n' "$*" >&2; }

usage() {
  cat <<EOF
make-bundle.sh — офлайн-пакет ups-monitoring-native для установки без интернета

Использование:
  ./tools/make-bundle.sh [опции]

Опции:
  -o, --output DIR   куда положить готовый tar (по умолчанию dist/ в репозитории)
      --arch ARCH    архитектура сервера: linux-amd64 (по умолчанию),
                     linux-arm64, linux-armv7, linux-armv6
  -h, --help         эта справка

Версии компонентов берутся из run.sh — пакет всегда совпадает с тем,
что установил бы штатный install.sh из этого же коммита.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    -o|--output) [ $# -ge 2 ] || die "для $1 нужен путь"; OUT_DIR="$2"; shift 2 ;;
    --arch)      [ $# -ge 2 ] || die "для $1 нужна архитектура"; ARCH="$2"; shift 2 ;;
    -h|--help)   usage; exit 0 ;;
    *)           die "неизвестный аргумент: $1  (справка: --help)" ;;
  esac
done

case "$ARCH" in
  linux-amd64|linux-arm64|linux-armv7|linux-armv6) : ;;
  *) die "неизвестная архитектура: $ARCH (бывают: linux-amd64, linux-arm64, linux-armv7, linux-armv6)" ;;
esac

# --- версии из run.sh: тот же источник, что и у install.sh ----------------
read_version() {
  local v
  v="$(sed -n "s/^$1=\"\([^\"]*\)\".*/\1/p" "$REPO_ROOT/run.sh" | head -n 1)"
  [ -n "$v" ] || die "не удалось определить версию $1 в run.sh — изменился формат скрипта"
  printf '%s' "$v"
}

SNMP_VER="$(read_version SNMP_VER)"
PROM_VER="$(read_version PROM_VER)"
GF_VER="$(read_version GF_VER)"

rel_url() {
  case "$1" in
    snmp) printf 'https://github.com/prometheus/snmp_exporter/releases/download/v%s/snmp_exporter-%s.%s.tar.gz' "$SNMP_VER" "$SNMP_VER" "$ARCH" ;;
    prom) printf 'https://github.com/prometheus/prometheus/releases/download/v%s/prometheus-%s.%s.tar.gz' "$PROM_VER" "$PROM_VER" "$ARCH" ;;
    graf) printf 'https://dl.grafana.com/oss/release/grafana-%s.%s.tar.gz' "$GF_VER" "$ARCH" ;;
  esac
}

rel_sums_url() {
  case "$1" in
    snmp) printf 'https://github.com/prometheus/snmp_exporter/releases/download/v%s/sha256sums.txt' "$SNMP_VER" ;;
    prom) printf 'https://github.com/prometheus/prometheus/releases/download/v%s/sha256sums.txt' "$PROM_VER" ;;
    graf) printf 'https://dl.grafana.com/oss/release/grafana-%s.%s.tar.gz.sha256' "$GF_VER" "$ARCH" ;;
  esac
}

rel_name() {
  case "$1" in
    snmp) printf 'snmp_exporter' ;;
    prom) printf 'prometheus' ;;
    graf) printf 'grafana' ;;
  esac
}

# --- зависимости машины сборки --------------------------------------------
step "Проверяю зависимости сборки"
for cmd in git curl tar sha256sum; do
  command -v "$cmd" >/dev/null 2>&1 || die "нет $cmd — он нужен для сборки пакета"
done
git -C "$REPO_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
  || die "$REPO_ROOT — не git-репозиторий (пакет собирается из git archive текущего коммита)"
ok "git, curl, tar, sha256sum на месте"
info "версии из run.sh: snmp_exporter $SNMP_VER, Prometheus $PROM_VER, Grafana $GF_VER"
info "архитектура: $ARCH"

BUILD="$(mktemp -d "${TMPDIR:-/tmp}/upsmon-bundle.XXXXXX")"
trap 'rm -rf "$BUILD"' EXIT

# --- 1. файлы репозитория --------------------------------------------------
step "Кладу файлы репозитория (git archive от текущего коммита)"
mkdir -p "$BUILD/stage"
git -C "$REPO_ROOT" archive --format=tar HEAD | tar -xf - -C "$BUILD/stage"
for f in install.sh run.sh stop.sh prometheus.yml snmp.yml; do
  [ -f "$BUILD/stage/$f" ] || die "в репозитории нет $f — изменилась структура проекта?"
done

# CRLF в shell-скриптах ломает запуск на Linux: «env: 'bash\r': No such file
# or directory». Так бывает, когда на машине сборки git конвертирует концы
# строк (core.autocrlf=true без .gitattributes). Ловим до упаковки, а не на
# сервере: репозиторий обязан содержать .gitattributes с «* text=auto eol=lf».
bad=""
while IFS= read -r -d '' f; do
  if [ -n "$(tr -cd '\r' < "$f")" ]; then
    bad="$bad ${f#"$BUILD/stage/"}"
  fi
done < <(find "$BUILD/stage" -type f \( -name '*.sh' -o -name '*.py' \) -print0)
if [ -n "$bad" ]; then
  die "в файлах из git archive есть CRLF:$bad
    Добавьте в корень репозитория .gitattributes со строкой «* text=auto eol=lf»,
    закоммитьте его и пересоберите пакет. Уже разосланные пакеты лечатся на
    сервере командой: sed -i 's/\r\$//' *.sh tools/*.sh"
fi
ok "файлы репозитория готовы, концы строк LF"

# --- 2. архивы компонентов и их контрольные суммы --------------------------
step "Скачиваю компоненты в pkg/ ($ARCH)"
mkdir -p "$BUILD/stage/pkg"
for comp in snmp prom graf; do
  url="$(rel_url "$comp")"
  sums_url="$(rel_sums_url "$comp")"
  file="$(basename "$url")"
  sums_file="$file.sha256"
  tmp="$BUILD/dl"
  mkdir -p "$tmp"

  info "$(rel_name "$comp"): скачиваю $file..."
  curl -fL --retry 3 --connect-timeout 20 -o "$tmp/$file" "$url" \
    || die "не удалось скачать $url (проверьте интернет на машине сборки)"
  curl -fsSL --retry 3 --connect-timeout 20 -o "$tmp/$sums_file" "$sums_url" \
    || die "не удалось скачать контрольную сумму: $sums_url"

  # Та же логика проверки, что у install.sh: sha256sums.txt со списком
  # (snmp_exporter, Prometheus) или файл с одной суммой (Grafana).
  case "$comp" in
    graf) expected="$(grep -oE '[0-9a-fA-F]{64}' "$tmp/$sums_file" | head -n 1)" ;;
    *)    line="$(grep -F "$file" "$tmp/$sums_file" | head -n 1)"
          expected="${line%% *}" ;;
  esac
  [ -n "$expected" ] || die "в $sums_file нет суммы для $file"
  actual="$(sha256sum "$tmp/$file" | awk '{print $1}')"
  [ "$expected" = "$actual" ] || die "контрольная сумма $file не совпала!
    ожидалось: $expected
    получено:  $actual"

  mv "$tmp/$file" "$BUILD/stage/pkg/$file"
  mv "$tmp/$sums_file" "$BUILD/stage/pkg/$sums_file"
  rm -rf "$tmp"
  ok "$(rel_name "$comp"): $file — sha256 проверена"
done

# --- 3. README офлайн-установки -------------------------------------------
NAME="ups-monitoring-native-offline-$(date +%Y%m%d)-$ARCH"
mkdir -p "$BUILD/$NAME"
cp -a "$BUILD/stage/." "$BUILD/$NAME/"
rm -rf "$BUILD/stage"

cat > "$BUILD/$NAME/README-OFFLINE.md" <<EOF
# Офлайн-пакет ups-monitoring-native

Собран tools/make-bundle.sh: этот каталог — сам репозиторий плюс pkg/ с архивами
компонентов и их контрольными суммами. На сервере интернет не нужен.

* архитектура: $ARCH (под другую — пересоберите с --arch)
* версии из run.sh: snmp_exporter $SNMP_VER, Prometheus $PROM_VER, Grafana $GF_VER

## Установка

1. Перенесите пакет на сервер:

   \`\`\`bash
   scp $NAME.tar admin@<сервер>:/tmp/
   \`\`\`

2. Распакуйте и запустите установщик (pkg/ он найдёт сам, рядом с install.sh):

   \`\`\`bash
   tar -xf /tmp/$NAME.tar -C /tmp
   cd /tmp/$NAME
   sudo ./install.sh -y
   \`\`\`

Полезные опции install.sh: \`-t 'IP:ИМЯ:РАСПОЛОЖЕНИЕ,...'\` (список ИБП),
\`-p 'пароль Grafana'\`, \`--no-start\`, \`--dir /opt/ups-monitoring-native\`.
Полная справка: \`./install.sh --help\`, подробности — docs/install.md.

## Как это работает

install.sh видит репозиторий рядом с собой и не скачивает его из GitHub,
а бинарники берёт из pkg/ (\`--pkg-dir DIR\` задаёт другой каталог).
Контрольные суммы проверяются как при обычной установке — по файлам
pkg/<архив>.sha256. Чего в pkg/ нет, будет скачано из интернета, если он есть.
EOF

# --- 4. упаковка -----------------------------------------------------------
step "Упаковываю $NAME.tar"
mkdir -p "$OUT_DIR"
OUT="$OUT_DIR/$NAME.tar"
tar -cf "$OUT" -C "$BUILD" "$NAME"
SIZE="$(du -h "$OUT" | awk '{print $1}')"
ok "готово: $OUT ($SIZE)"
info ""
info "Перенос на сервер и установка:"
info "  scp $OUT admin@<сервер>:/tmp/"
info "  ssh admin@<сервер>"
info "  tar -xf /tmp/$NAME.tar -C /tmp && sudo /tmp/$NAME/install.sh -y"
