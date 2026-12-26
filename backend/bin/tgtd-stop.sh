#!/bin/sh
# Stop tgtd reliably under systemd (ExecStop + KillMode=none).
# The running process is named after the musl loader, not "tgtd".
BIN=$(cd "$(dirname "$0")" && pwd)

find_loader_pids() {
    ps w 2>/dev/null \
        | grep 'ld-musl-aarch64.so.1' \
        | grep "$BIN/tgtd" \
        | grep -v grep \
        | awk '{print $1}'
}

find_port_pids() {
    ss -tlnp 2>/dev/null \
        | grep ':3260' \
        | grep -o 'pid=[0-9]*' \
        | cut -d= -f2
}

for pid in $(find_loader_pids); do
    kill -9 "$pid" 2>/dev/null || true
done
for pid in $(find_port_pids); do
    kill -9 "$pid" 2>/dev/null || true
done

rm -f /var/run/tgtd/socket.0.lock /var/run/tgtd/socket.0 2>/dev/null || true

i=0
while [ "$i" -lt 20 ]; do
    [ -z "$(find_port_pids)" ] && break
    for pid in $(find_port_pids); do
        kill -9 "$pid" 2>/dev/null || true
    done
    sleep 1
    i=$((i + 1))
done
sleep 2
exit 0
