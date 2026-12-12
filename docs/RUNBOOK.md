# Incident runbook — search before solving

Team rule: **never solve it twice.** Before investigating any incident, the
triage agent searches shared knowledge in the Meko datapack
(`knowledgebase_search`) for the symptom and error signature. If a promoted
fix exists, apply it and verify — do not re-investigate. Only a verified fix
is promoted (`memory_add` + `memory_promote`) so the next agent, in a fresh
session with an empty context, finds it.

## Known recurring incidents and their promoted fixes

### Pagination drops the last page
Symptom: `GET /items?page=3` returns `[]` although 25 items exist with
`page_size=10`; the listing endpoint shows an empty final page while the
total count says more rows exist. Root cause: offset computed as
`page * page_size` with 1-based pages, skipping a full page.
Fix: `offset = (page - 1) * page_size`. Regression test: last page returns
rows 21-25.

### Timezone-naive expiry comparison
Symptom: session tokens expire immediately for users east of UTC; login
succeeds, then the next request is 401 for some regions only. Root cause:
`datetime.utcnow()` (naive) compared with the timezone-aware expiry from the
JWT. Fix: use `datetime.now(timezone.utc)` everywhere and store expiry as
aware UTC. Never strip `tzinfo` to compare wall clocks.

### Retry loop double-charges on timeout
Symptom: customers are charged twice when the payment gateway times out;
duplicate charges appear only under gateway latency spikes. Root cause: the
retry re-sends the charge without an idempotency key, and the first attempt
actually succeeded. Fix: generate one idempotency key per order, persist it
before the first send, and reuse it across every retry so the gateway
dedupes.

### Cache stampede after deploy
Symptom: DB CPU hits 100% for about two minutes after every deploy; cache
hit rate collapses, then recovers. Root cause: cache keys include the app
version, so every deploy cold-starts the whole cache. Fix: drop the version
from the cache key; use an explicit schema version only when the cached
shape changes. Also keep `tenant_id` in cache keys — a key without it serves
one tenant another tenant's cached config.

### CSV import mangles leading zeros
Symptom: imported SKUs lose leading zeros (`00123` becomes `123`) and product
codes from the supplier CSV no longer match warehouse labels. Root cause:
the CSV reader infers a numeric type for all-digit columns. Fix: force
`dtype=str` for the `sku` column and validate against `^[0-9]{5}$`.

### WebSocket reconnect storm
Symptom: after a server restart, clients reconnect in a thundering herd and
OOM the node; connection spike 50x normal for one minute. Root cause: fixed
1s reconnect delay, no jitter, no backoff. Fix: exponential backoff with
full jitter, `delay = random(0, min(30s, 2^attempt))`.

## Process checklist

1. Triage: search shared knowledge first; record the conversation.
2. Fix: apply the promoted fix on a hit, otherwise investigate cold.
3. Verify: run the executable check / tests; only then promote.
4. Promote: `memory_add` the root cause, fix, and decision trace (what was
   ruled out, and why), then `memory_promote` it to shared knowledge.
5. Prove it: store `results.json` and the patches as artifacts and record
   per-run token usage with `track_token_usage`.
