#!/bin/sh
# Enable the Tor control port with a hashed password derived from the shared
# container secret (never stored in the image). Used for live circuit stats.
if [ -n "$TOR_CONTROL_PASSWORD" ]; then
  HASH=$(tor --hash-password "$TOR_CONTROL_PASSWORD" | tail -n 1)
  printf '\nControlPort 0.0.0.0:9051\nHashedControlPassword %s\n' "$HASH" >> /etc/tor/torrc
fi
exec tor -f /etc/tor/torrc
