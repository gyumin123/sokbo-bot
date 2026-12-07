#!/bin/bash
# GitHub에 새 커밋이 있으면 받아서 테스트하고, 통과할 때만 봇을 재시작한다.
# 테스트가 실패하면 이전 커밋으로 되돌리고 재시작하지 않는다 (기존 봇은 계속 돈다).
# 이 스크립트는 sokbo-bot 폴더와 sokbo-bot 서비스만 건드린다.
set -u
USER_NAME="$1"; DIR="$2"
USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"
as_user() { runuser -u "$USER_NAME" -- env HOME="$USER_HOME" "$@"; }
cd "$DIR" || exit 1

as_user git fetch -q origin main || { echo "fetch 실패"; exit 0; }
LOCAL=$(as_user git rev-parse HEAD); REMOTE=$(as_user git rev-parse origin/main)
[ "$LOCAL" = "$REMOTE" ] && exit 0

echo "업데이트 발견: ${LOCAL:0:7} -> ${REMOTE:0:7}"
as_user git merge -q --ff-only origin/main || { echo "fast-forward 불가, 건너뜀"; exit 0; }
if as_user python3 -m unittest discover -s tests -q; then
    systemctl restart sokbo-bot
    echo "테스트 통과, 재시작 완료 (${REMOTE:0:7})"
else
    as_user git reset -q --hard "$LOCAL"
    echo "테스트 실패: ${LOCAL:0:7}로 되돌림, 재시작 안 함"
fi
