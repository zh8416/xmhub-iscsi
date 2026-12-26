#!/bin/sh
# Launch bundled musl-linked tgtd in the foreground under systemd.
BIN=$(cd "$(dirname "$0")" && pwd)
THREADS=4
if [ -r /run/xmhub-iscsi/io_threads ]; then
    read -r THREADS < /run/xmhub-iscsi/io_threads || THREADS=4
fi
case "$THREADS" in ''|*[!0-9]*) THREADS=4 ;; esac
[ "$THREADS" -ge 1 ] && [ "$THREADS" -le 16 ] || THREADS=4
exec "$BIN/ld-musl-aarch64.so.1" "$BIN/tgtd" -f -d 0 --nr_iothreads "$THREADS"
