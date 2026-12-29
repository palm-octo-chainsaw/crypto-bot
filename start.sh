#!/bin/sh
# Run a command as the user `bot`, who can change neither the code nor the system.
# Root is only there to hand over the volumes: their files belong to it up to v1.17,
# and so does whatever is copied in by hand.
set -e
[ "$(id -u)" = 0 ] || exec "$@"
for dir in config logs .trw_session; do
    [ ! -d "$dir" ] || chown -R bot:bot "$dir"
done
export HOME=/home/bot
exec setpriv --reuid=bot --regid=bot --init-groups --no-new-privs "$@"
