#!/bin/sh
# Keeps Musafir's search up to date, forever. Run it as a service (deploy/musafir-keep-fresh.service).
#
# Each round:
#   1. extract the pages crawled since last round and add them to the keyword index
#   2. publish them, and the vectors made last round, to the live database: searchable at once, no restart
#   3. once a day (after 3 AM): fetch the oldest pages again, archive HTML, recompute PageRank, publish those
#   4. make vectors for up to EMBED_MINUTES (default 120), then start the next round
#
# So a crawled page is searchable by keyword within about EMBED_MINUTES, and by meaning a round later.
# A step that fails is logged and retried next round; the loop itself never stops.
cd "$(dirname "$0")/.." || exit 1
if [ -f .env ]; then set -a; . ./.env; set +a; fi
export PATH="/usr/local/bin:/usr/bin:/bin:$PATH"
EMBED_MINUTES="${EMBED_MINUTES:-120}"
SERVE_DB="${SERVE_DB:-data/serve.db}"
musafir=.venv/bin/musafir

log() { echo "$(date '+%F %T') $*"; }
step() {  # run a musafir command; on failure log it and carry on
  log "musafir $*"
  "$musafir" "$@" || log "FAILED: musafir $* (will try again next round)"
}

# One refresh at a time: deploy/daily.sh (a full rebuild) uses the same lock, so whichever starts second waits.
exec 9>data/daily.lock
log "waiting for any other refresh to finish"
flock 9
log "keep-fresh started"

while true; do
  step index --keywords-only
  step publish "$SERVE_DB"

  today=$(date +%F)
  if [ "$(date +%H)" -ge 3 ] && [ "$(cat data/last-daily 2>/dev/null)" != "$today" ]; then
    step recrawl
    if [ -n "${MUSAFIR_ARCHIVE_DB:-}" ] && [ -d "$(dirname "$MUSAFIR_ARCHIVE_DB")" ]; then
      step archive "$MUSAFIR_ARCHIVE_DB"  # skipped while the archive disk is unplugged
    fi
    step rank
    step index --keywords-only  # pages the recrawl fetched again
    step publish "$SERVE_DB" --ranks
    echo "$today" > data/last-daily
  fi

  step embed --minutes "$EMBED_MINUTES"
  sleep 60  # if everything failed fast, don't spin
done
