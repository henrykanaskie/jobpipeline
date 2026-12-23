#!/usr/bin/env bash
# Export the snapshot and deploy web/ to Vercel. Schedule every 2 h, e.g. crontab:
#   0 */2 * * * cd /path/to/jobpipeline && ./scripts/publish_web.sh >> /tmp/publish_web.log 2>&1
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; source .env; set +a
# Fit scores and application statuses are left out: the site is public by default. Once Deployment
# Protection covers the production URL, set PUBLISH_PRIVATE=1 in .env to include them.
private=
if [ "${PUBLISH_PRIVATE:-}" = 1 ]; then private=--private; fi
python -m jobpipeline.export --out web/data.json $private
# The CLI reads VERCEL_TOKEN from the environment; an argument would show up in `ps`.
: "${VERCEL_TOKEN:?set VERCEL_TOKEN in .env}"
npx --yes vercel@69.10.0 deploy --prod --yes web/
