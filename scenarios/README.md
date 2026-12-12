# Scenarios — 6 recurring incidents

Each folder is a tiny sample repo: `buggy.py` (broken module),
`test_buggy.py` (unittest suite that FAILS on the buggy code and passes
after the fix), and `incident.json` (symptom, error signature, tags, and
how this bug class realistically recurs).

| # | Incident | Bug class |
|---|----------|-----------|
| 01 | Last item of every listing page missing | pagination off-by-one |
| 02 | UTC+7 users logged out immediately | tzinfo stripped before compare |
| 03 | Strangers' items in new shoppers' carts | mutable default argument |
| 04 | Customer charged twice after retry | idempotency key never checked |
| 05 | Tenant sees another tenant's config | cache key missing tenant |
| 06 | Invoices one cent short | float money + truncation |

Run one scenario's tests directly (expected to fail before the fix):

    cd scenarios/incident_01_pagination && python3 -m unittest -v

Run the full cold -> warm harness over all six (different agent team on
the warm run, shared-memory hit required):

    python3 -m src.agents        # from the repo root
    python3 -m unittest discover -s tests -v
