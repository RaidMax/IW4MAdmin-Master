#!/bin/sh
# Downloads GeoLite2 databases into /data and keeps them current.
# A download only replaces the existing file if it looks like a valid MaxMind database,
# so a bad or truncated download never takes the master's fallback offline.

SOURCE="${GEOIP_SOURCE:-https://github.com/P3TERX/GeoLite.mmdb/raw/download}"
EDITIONS="${GEOIP_EDITIONS:-GeoLite2-City GeoLite2-ASN}"
INTERVAL="${GEOIP_INTERVAL_SECONDS:-43200}"
MIN_BYTES=1000000

log() { echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') $*"; }

update() {
    edition="$1"
    target="/data/$edition.mmdb"
    tmp="/data/.$edition.mmdb.download"

    if ! curl -fsSL --retry 3 --retry-delay 10 --connect-timeout 20 --max-time 600 \
        -o "$tmp" "$SOURCE/$edition.mmdb"; then
        log "$edition: download failed"
        rm -f "$tmp"
        return
    fi

    size=$(wc -c < "$tmp")
    # every MaxMind DB ends with a metadata section (within the last 128KiB) that starts with
    # "\xAB\xCD\xEFMaxMind.com"; map binary bytes to dots first since busybox grep can't search raw binary
    if [ "$size" -lt "$MIN_BYTES" ] ||
        ! tail -c 131072 "$tmp" | tr '\000-\037\177-\377' '.' | grep -q 'MaxMind\.com'; then
        log "$edition: downloaded file is not a valid MaxMind database ($size bytes); keeping existing"
        rm -f "$tmp"
        return
    fi

    if [ -f "$target" ] && cmp -s "$tmp" "$target"; then
        log "$edition: unchanged"
        rm -f "$tmp"
        return
    fi

    chmod 644 "$tmp"
    mv -f "$tmp" "$target"   # atomic replace on the same volume
    log "$edition: updated ($size bytes)"
}

while true; do
    for edition in $EDITIONS; do
        update "$edition"
    done
    sleep "$INTERVAL"
done
