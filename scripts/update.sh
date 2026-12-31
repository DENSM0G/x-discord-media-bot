#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_NAME="x-discord-bot"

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

if [ ! -d "$COOKIES_DIR" ]; then
    mkdir -p "$COOKIES_DIR" 2>/dev/null || $SUDO mkdir -p "$COOKIES_DIR"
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
    echo "Настройка прав доступа к ${COOKIES_DIR} для пользователя xbot..."
    $SUDO chown -R xbot:xbot "$COOKIES_DIR"
    $SUDO chmod 750 "$COOKIES_DIR"
    $SUDO find "$COOKIES_DIR" -maxdepth 1 -type f -name '*.txt' -exec chmod 640 {} +
fi

echo "Обновление библиотек и экстракторов (gallery-dl, yt-dlp)..."
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install --upgrade gallery-dl yt-dlp

echo "Перезапуск сервиса $SERVICE_NAME..."
$SUDO systemctl restart "$SERVICE_NAME"
$SUDO systemctl status "$SERVICE_NAME" --no-pager