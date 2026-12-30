#!/usr/bin/env bash
set -euo pipefail

# 買いライン監視アプリ 日次自動更新 cron 登録スクリプト (Linux / macOS)
# 月〜土 17:30 JST に daily_update.py を自動実行します
# （平日: 当日東京15:30・香港17:00・前夜米国/欧州終値、土曜: 金曜夜の米国/欧州終値を反映）

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="$(command -v python3)"
LOG_FILE="${APP_DIR}/data/daily_update.log"
CRON_LINE="30 17 * * 1-6 TZ=Asia/Tokyo ${PYTHON_BIN} ${APP_DIR}/daily_update.py >> ${LOG_FILE} 2>&1 # buy-line-monitor-daily"

(crontab -l 2>/dev/null | grep -v "buy-line-monitor-daily" || true; echo "${CRON_LINE}") | crontab -
echo "登録完了: ${CRON_LINE}"
echo "現在のcrontab:"
crontab -l | grep "buy-line-monitor-daily"
