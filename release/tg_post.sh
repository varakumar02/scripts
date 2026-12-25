#!/usr/bin/env bash
# Posts a build in Telegram. ./tg_post.sh -h shows how; every ROM has its folder in telegram/.
exec python3 "$(dirname "$(readlink -f "$0")")/tg_post.py" "$@"
