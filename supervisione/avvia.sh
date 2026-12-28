#!/bin/sh
# Avvia la supervisione (lanciare con: sh avvia.sh): salva l'ambiente per crond, scrive la riga di cron
# (giro.sh ogni 5 min) e avvia crond. Da rilanciare dopo ogni riavvio
# dell'add-on Claude Code (HA avvisa con "supervisione ferma").
#
# Dal 29/11/2026 l'add-on non lascia scrivere in /var/spool/cron (anche con
# "!"): crond usa una sua cartella in stato/cron (-c). Un solo crond alla
# volta, garantito dal lock stato/crond.lock (senza /proc non c'è pgrep).

DIR=/homeassistant/salumi/supervisione
CRON=$DIR/stato/cron
LOCK=$DIR/stato/crond.lock
LOGCRON=/share/salumi/crond.log
RIGA="*/5 * * * * /bin/sh $DIR/giro.sh >/dev/null 2>&1"

if [ ! -x /usr/local/bin/claude ]; then
  echo "Qui non c'è claude ($(hostname)): lanciare dalla pagina dell'add-on Claude Code, non dal Terminal & SSH." >&2
  exit 1
fi
if [ -z "$SUPERVISOR_TOKEN" ]; then
  echo "Manca SUPERVISOR_TOKEN: lanciare dalla pagina dell'add-on Claude Code con '!'." >&2
  exit 1
fi

mkdir -p "$DIR/stato" "$CRON" /share/salumi
umask 077
cat > "$DIR/stato/ambiente" <<EOF
SUPERVISOR_TOKEN='$SUPERVISOR_TOKEN'
PATH='$PATH'
export SUPERVISOR_TOKEN PATH
EOF
chmod +x "$DIR/giro.sh"

echo "$RIGA" > "$CRON/root" || { echo "ERRORE: non riesco a scrivere $CRON/root" >&2; exit 1; }
# crond rilegge la cartella quando trova cron.update
echo root > "$CRON/cron.update"

if flock -n "$LOCK" true; then
  # setsid: crond sopravvive anche se lo lancia un compito headless (rilancio automatico da HA)
  nohup setsid flock -n "$LOCK" crond -f -c "$CRON" -L "$LOGCRON" >/dev/null 2>&1 &
  sleep 2
fi

echo "Riga di cron:"
cat "$CRON/root"
if flock -n "$LOCK" true; then
  echo "ATTENZIONE: crond non attivo (vedi $LOGCRON)"
  exit 1
fi
echo "crond attivo"
