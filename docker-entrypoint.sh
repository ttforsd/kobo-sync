#!/bin/sh
set -eu

# Headed Chromium needs a display. In-container default: start Xvfb on :99.
# Skip when using an external browser over CDP or an existing DISPLAY.
if [ "${TWBOOK_FETCH_MODE:-browser}" != "http" ] \
   && [ -z "${BROWSER_CDP_URL:-}" ] \
   && [ -z "${DISPLAY:-}" ]; then
    Xvfb :99 -screen 0 1280x900x24 -nolisten tcp >/tmp/xvfb.log 2>&1 &
    export DISPLAY=:99
    sleep 1
fi

exec "$@"
