#!/bin/bash
# 최초 1회 설치: systemd 유닛 등록 후 봇과 자동 업데이트 타이머를 켠다.
# 사용법: cd ~/sokbo-bot && sudo bash deploy/install.sh
set -e
DIR="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME="${SUDO_USER:-$(stat -c %U "$DIR")}"
[ -f "$DIR/.env" ] || { echo ".env가 없습니다. 먼저 키를 넣어 주세요."; exit 1; }
chmod +x "$DIR/deploy/auto-update.sh"
for f in sokbo-bot.service sokbo-update.service sokbo-update.timer; do
    sed "s#__USER__#$USER_NAME#g; s#__DIR__#$DIR#g" "$DIR/deploy/$f" > "/etc/systemd/system/$f"
done
systemctl daemon-reload
systemctl enable --now sokbo-bot.service sokbo-update.timer
systemctl --no-pager status sokbo-bot.service | head -5
echo "설치 완료. 로그: journalctl -u sokbo-bot -f / 발송 기록: tail -f $DIR/outbox.log"
