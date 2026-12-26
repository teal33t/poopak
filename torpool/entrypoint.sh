#!/bin/sh
# Build a fresh runtime torrc on every container start (docker restart reuses
# the filesystem, so appending to /etc/tor/torrc directly would duplicate the
# ControlPort on the second start). The hash is derived from a shared container
# secret; the plaintext password is never written to disk.
RUNTIME=/etc/tor/torrc.runtime
cp /etc/tor/torrc "$RUNTIME"
if [ -n "$TOR_CONTROL_PASSWORD" ]; then
  HASH=$(tor --hash-password "$TOR_CONTROL_PASSWORD" | tail -n 1)
  printf '\nControlPort 0.0.0.0:9051\nHashedControlPassword %s\n' "$HASH" >> "$RUNTIME"
fi
exec tor -f "$RUNTIME"
