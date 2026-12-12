# Architecture — Never Solve It Twice

## Goal

Prove, with measurements rather than claims, that a shared context layer
(Meko) makes a team of agents stop re-solving the same incident: the second
solve should cost a fraction of the tokens, LLM calls, and time of the
first — at equal fix quality.

## Components

```
┌─────────────┐   ┌─────────────┐   ┌──────────────┐
│ src/        │   │ src/        │   │ bench/       │
│  agents.py  │──▶│  meko_      │   │  run_bench.py│
│ triage/fix/ │   │  client.py  │   │  results.json│
│ verify      │   │  (MCP/REST) │   └──────┬───────┘
└─────────────┘   └──────┬──────┘          │ same memory interface
                         │                 ▼
                  ┌──────▼─────────────────────────┐
                  │ Meko datapack (shared)         │
                  │ conversations · memory ·       │
                  │ knowledge · artifacts ·        │
                  │ decision traces · token usage     │
                  └────────────────────────────────┘
```

- **Agents** (`src/agents.py`): triage classifies the incident and searches memory
  first; fix applies either a retrieved fix or a newly investigated one;
  verify runs the incident's tests and only then allows promotion. Agents
  are stateless between sessions — everything that must survive lives in
  the datapack.
- **Meko client** (`src/meko_client.py`): thin wrapper over the Meko MCP
  endpoint (`https://mcp.mekodata.ai/mcp`, streamable HTTP, API key from
  env only). Exposes the memory surface the harness and benchmark share:
  `search`, `add`, `promote`, plus conversation, knowledge-base, artifact,
  and token-tracking calls. (`src/meko_trace.py` is the recorder that
  drives those calls per incident run and writes the committable
  evidence file.) Note: the live MCP surface (49 tools, enumerated
  12 Dec 2026) has **no Postgres/SQL tool**; structured incident rows
  therefore live in the `patches.json` artifact and memory metadata.
- **Benchmark** (`bench/run_bench.py`): self-contained runner comparing
  baseline vs warm on the same incident set. Depends only on the memory
  interface, so it runs against Meko or against the local simulation
  without code changes.
- **Scenarios** (`scenarios/`): recurring-incident definitions for the live
  harness (the benchmark embeds its own copy so it runs standalone).

## Memory interface (the seam)

Both backends implement the same three operations, which is what makes the
benchmark honest and portable:

| Operation | Meko | Local simulation |
|---|---|---|
| `add(entry)` | `memory_add` (+ conversation messages, artifact rows) | append to in-process list |
| `promote(id)` | `memory_promote` to shared knowledge | set `promoted=True` |
| `search(query)` | `knowledgebase_search` over promoted fixes (live-verified; `context_search` KB bucket returned empty for promoted memories, 12 Dec 2026) | keyword-overlap over promoted entries |

The simulation is a *stand-in for integration*, not a model of Meko's
retrieval quality. Its retrieval is deliberately simple (keyword overlap,
threshold ≥ 2) so a warm-arm hit in simulation means "the strategy works",
not "Meko search is this good/bad". Real retrieval quality is measured only
in the `--memory meko` run.

## Solve flows

### Cold (first occurrence)

1. Triage opens a conversation for the incident, searches memory (miss —
   recorded, because a miss is data too).
2. Fix investigates: reads repo context, forms hypotheses, patches.
3. Verify runs tests. **Only a verified fix is promoted** — unverified
   guesses never enter shared knowledge, so memory cannot poison later
   agents.
4. On pass: `memory_add` (symptom, root cause, fix, decision trace),
   `memory_promote`, conversation messages recorded, patches stored as
   artifact, token usage tracked (`track_token_usage`).

### Warm (recurrence, fresh session, possibly different agent/model)

1. Triage searches shared knowledge *before* solving (`knowledgebase_search` over promoted fixes).
2. On hit: fix applies the retrieved fix; the decision trace tells it what
   was already ruled out, so it does not re-litigate dead ends.
3. Verify runs the same tests as the cold solve — equal quality bar.
4. On miss: degrade to the cold path and record `memory_hit=false`. The
   benchmark counts this honestly instead of hiding it.

### Baseline (benchmark control arm)

Same incident, fresh context, memory access disabled: repo context is
stuffed into the prompt and the agent re-investigates end to end. This is
the "agents forget" world the project argues against.

## Decision traces, not just answers

A stored fix without its reasoning is fragile: the next agent cannot tell
whether the fix fits a variant symptom. Each memory entry therefore carries
the trace — reproduction, hypotheses ruled out and why, the change, the
regression test. The warm prompt includes the trace; the token cost of
carrying it is part of the measured warm arm, not hidden.

## Benchmark design and validity

- **Same incidents, both arms**, second-solve wording varied from the first
  report, so retrieval must generalise beyond string matching.
- **Equal quality bar**: pass = executable check of the corrected logic
  (simulation) / incident test suite (live harness). A cheaper-but-wrong
  warm solve counts as a failure, not a saving.
- **Amortisation reported**: cold + warm vs cold + baseline. Memory pays
  full price once; the claim is about recurrences, and the numbers show
  the break-even instead of hiding the cold cost.
- **Token estimation** in simulation: `ceil(chars/4)` applied identically
  to both arms — it measures context each strategy must carry. Live runs
  replace estimates with provider-reported usage + `track_token_usage`.
- **Wall time** in simulation is harness CPU time and is labelled as such;
  it is not LLM latency and must not be quoted as a speedup.
- **Backend is recorded** in `results.json` (`local-simulation` vs `meko`,
  plus fallback reason). Simulated numbers are never presented as Meko or
  LLM results — the live Meko run (12 Dec 2026, 6/6 warm hits) is in the README table with its caveats.
- **Known limits**: six incidents is a demonstration set, not a statistical
  sample; simulation call counts (baseline 4–5, warm 2) encode the strategy
  shapes, and the live harness must confirm them; keyword retrieval in
  simulation is weaker than semantic search, so simulation hit rate is a
  floor, not a prediction.

## Quota budget (Meko free plan)

Free-plan quota is one-time for the account lifetime, so the live run is
budgeted before it starts: one datapack, smoke tests kept minimal, benchmark
run once per configuration, `results.json` stored as an artifact rather than
re-derived. Actual spend of the traced live run (12 Dec 2026, from
`bench/trace_evidence.json` tool-call counts): 12 conversations, 36 message
turns, 12 token-usage rows, 7 knowledge-base searches, 2 artifact puts +
1 get, 1 KB upload — plus the earlier 6 memory adds + 6 promotes. Far
inside the free limits, with headroom for the demo recording. Conversation
`session_id`s and message `seed`s are deterministic, so re-running the same
day's trace dedupes instead of double-spending turns.

## Security

- API keys only via `.env` (mode 600, gitignored); `.env.example` carries
  names, never values.
- No user/personal data in datapack content — incidents are synthetic.
- Secret scan of the repo before every push.

## Failure modes handled

| Failure | Behaviour |
|---|---|
| Meko client/key unavailable | Benchmark falls back to local simulation, warns, records reason |
| Memory search miss on recurrence | Warm arm degrades to cold path, `memory_hit=false` recorded |
| Retrieved fix fails verification | Not re-promoted; incident returns to investigation; failure recorded |
| Wrong-incident retrieval | Treated as miss in benchmark; live harness verifies before applying |
