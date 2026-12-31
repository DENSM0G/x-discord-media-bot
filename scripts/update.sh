#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_NAME="x-discord-bot"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
else
    SUDO="sudo"
fi

cd "$PROJECT_DIR"
echo "Обновление кода из GitHub..."
git pull

# Миграция устаревшего config/cookies.txt -> config/cookies/
COOKIES_DIR="${PROJECT_DIR}/config/cookies"
LEGACY_COOKIES="${PROJECT_DIR}/config/cookies.txt"
TMP_DIR="${PROJECT_DIR}/tmp"

if [ ! -d "$COOKIES_DIR" ]; then
    mkdir -p "$COOKIES_DIR" 2>/dev/null || $SUDO mkdir -p "$COOKIES_DIR"
fi

if [ ! -d "$TMP_DIR" ]; then
    mkdir -p "$TMP_DIR" 2>/dev/null || $SUDO mkdir -p "$TMP_DIR"
fi

if $SUDO test -f "$LEGACY_COOKIES"; then
    if ! $SUDO test -e "${COOKIES_DIR}/1.txt"; then
        TARGET_COOKIES="${COOKIES_DIR}/1.txt"
    elif ! $SUDO test -e "${COOKIES_DIR}/legacy_cookies.txt"; then
        TARGET_COOKIES="${COOKIES_DIR}/legacy_cookies.txt"
    else
        idx=2
        while $SUDO test -e "${COOKIES_DIR}/legacy_cookies_${idx}.txt"; do
            idx=$((idx + 1))
        done
        TARGET_COOKIES="${COOKIES_DIR}/legacy_cookies_${idx}.txt"
    fi

    echo "Миграция cookies: ${LEGACY_COOKIES} -> ${TARGET_COOKIES}"
    $SUDO mv "$LEGACY_COOKIES" "$TARGET_COOKIES"
fi

# Права доступа для изолированного пользователя xbot (если он существует в системе)
if id -u xbot >/dev/null 2>&1; then
    echo "Настройка прав доступа к ${COOKIES_DIR} и ${TMP_DIR} для пользователя xbot..."
    $SUDO chown -R xbot:xbot "$COOKIES_DIR" "$TMP_DIR"
    $SUDO chmod 750 "$COOKIES_DIR" "$TMP_DIR"
    $SUDO find "$COOKIES_DIR" -maxdepth 1 -type f -name '*.txt' -exec chmod 640 {} +
fi

# Обновление параметров аллокатора glibc в systemd-юните
if $SUDO test -f "$SERVICE_FILE"; then
    UNIT_UPDATED=0
    if ! $SUDO grep -Eq '^[[:space:]]*Environment=.*MALLOC_ARENA_MAX=' "$SERVICE_FILE"; then
        echo "Добавление Environment=MALLOC_ARENA_MAX=2 в ${SERVICE_FILE}..."
        $SUDO sed -i '/^\[Service\]/a Environment=MALLOC_ARENA_MAX=2' "$SERVICE_FILE"
        UNIT_UPDATED=1
    fi
    if ! $SUDO grep -Eq '^[[:space:]]*Environment=.*MALLOC_TRIM_THRESHOLD_=' "$SERVICE_FILE"; then
        echo "Добавление Environment=MALLOC_TRIM_THRESHOLD_=131072 в ${SERVICE_FILE}..."
        $SUDO sed -i '/^\[Service\]/a Environment=MALLOC_TRIM_THRESHOLD_=131072' "$SERVICE_FILE"
        UNIT_UPDATED=1
    fi
    if [ "$UNIT_UPDATED" -eq 1 ]; then
        echo "Перезагрузка конфигурации systemd (daemon-reload)..."
        $SUDO systemctl daemon-reload
    fi
fi

echo "Обновление библиотек и экстракторов (gallery-dl, yt-dlp)..."
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install --upgrade gallery-dl yt-dlp

echo "Перезапуск сервиса $SERVICE_NAME..."
$SUDO systemctl restart "$SERVICE_NAME"
$SUDO systemctl status "$SERVICE_NAME" --no-pager