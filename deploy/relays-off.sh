#!/bin/sh
# Drive both relay inputs HIGH (= OFF, active-low) from outside Python.
# Used by systemd ExecStartPre / ExecStopPost (deploy/systemd/beeguard.service).
# Pins must match configs (relay.channels.light.pin / siren.pin): BCM 17 and 22.
# Requires access to the GPIO controller (user in group "gpio").
set -u
status=0
for pin in 17 22; do
    if ! pinctrl set "$pin" op dh; then
        echo "beeguard: could not force GPIO$pin HIGH (relay OFF)" >&2
        status=1
    fi
done
exit $status
