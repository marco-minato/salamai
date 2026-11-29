#!/bin/sh
# Ferma la supervisione: svuota la riga di giro.sh nel cron di stato/cron
# (crond resta acceso ma non lancia più niente). Un controllo già in corso
# finisce da solo (massimo 20 min).

DIR=/homeassistant/salumi/supervisione
CRON=$DIR/stato/cron
mkdir -p "$CRON"
: > "$CRON/root"
echo root > "$CRON/cron.update"
echo "Supervisione fermata. Righe di cron rimaste:"
cat "$CRON/root"
