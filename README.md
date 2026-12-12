# Never Solve It Twice

**A three-agent support team with one shared memory — so the second time an
incident shows up, nobody investigates it again.**

Built for [ContextCon: Remember Everything](https://www.hackerearth.com/lp/challenges/contextcon)
(Yugabyte / Meko) — Theme 02, *Agentic support: search before solving, learn
from every fix, learn from people, prove it*, with the token-efficiency
measurement of Theme 08 as the proof.

## The problem

Agents forget. Every new session starts from an empty context, so the same
bug gets re-investigated, re-diagnosed, and re-fixed from scratch — burning
tokens, LLM calls, and time, and sometimes landing on a worse fix than the
one that already worked. The knowledge existed; it just lived in a dead
session.

## How it works

Three agents — **triage**, **fix**, **verify** — share one
[Meko](https://mekodata.ai) datapack as their context layer:

1. **Cold solve.** Agent A hits an incident for the first time. It
   investigates, fixes, and verifies it the expensive way.
2. **Promote.** The fix, root cause, and full decision trace are written to
   shared memory and promoted to shared knowledge, so every other agent can
   find them. The run itself is recorded as a Meko conversation
   (triage/fix/verify messages) with per-run token usage, and the
   structured incident rows (id, symptom, root cause, fix, verification)
   are stored as a `patches.json` artifact.
3. **Warm solve.** Later, Agent B — a different session with an empty
   context — gets the same incident, reported in different words. Before
   solving, it searches shared knowledge (`knowledgebase_search` over
   the promoted fixes), retrieves the
   promoted fix + decision trace, applies it, and verifies. No
   re-investigation.
4. **Prove it.** A benchmark runs the same recurring incidents both ways —
   baseline (no memory, context stuffing) vs warm (shared memory) — and
   records tokens, LLM calls, wall time, and test pass/fail.

```mermaid
flowchart LR
    subgraph Cold["First time (cold)"]
        A1[Agent A: triage] --> A2[Agent A: fix] --> A3[Agent A: verify]
        A3 -->|decision trace + fix| P[Promote to shared knowledge]
    end
    P --> M[(Meko datapack<br/>memory · knowledge · artifacts<br/>conversations · token tracking)]
    subgraph Warm["Second time (warm, fresh session)"]
        B1[Agent B: triage] -->|knowledgebase_search| M
        M -->|retrieved fix + trace| B2[Agent B: apply fix] --> B3[Agent B: verify]
    end
```

## How Meko is used

Meko is the only context layer — no agent keeps private state that matters.

| Meko capability | Use in this project | Live evidence (12 Dec 2026, `bench/trace_evidence.json`) |
|---|---|---|
| Conversations (`conversation_create` / `conversation_add_message`) | One stored conversation per incident run; triage, fix, and verify each append a message | 12 conversations (6 cold + 6 warm) × 3 messages = 36 turns; `conversation_get` read-back of the warm INC-01 conversation returned its messages |
| Memory (`memory_add`) | Root cause + fix + decision trace written after every verified solve | 6 memories added in the first live run |
| Learning / promotion (`memory_promote`) | Verified fixes promoted from agent memory to shared knowledge | 6 promoted; `datapack_describe` reports `collective_memory_count = 6` |
| Knowledge base (`knowledgebase_upload_document` / `knowledgebase_search`) | `docs/RUNBOOK.md` uploaded (presigned multipart) and searched before solving | Upload HTTP 204, document state `completed`, `knowledge_base_file_count = 1`; runbook search hit at rerank 0.9997 |
| Context search (`knowledgebase_search`; `context_search`) | Warm agent's first step: search before solving (see live note below) | Warm arm retrieved the correct promoted fix 6/6 (top rerank 0.998 spot-checked) |
| Artifacts (`artifact_put` / `artifact_get`) | Benchmark `results.json` and exported `patches.json` stored in the datapack | Both stored (`stored_in: db`); `artifact_get` round-trip of `results.json` hash-matches the local file (sha256 `50838b70…`, 6,473 bytes) |
| Decision tracing | The trace (what was ruled out, and why) is stored with the fix and in the triage message, not just the answer | Decision traces are in the 6 promoted memories, the runbook, and every cold conversation's triage message |
| Token tracking (`track_token_usage`) | Per-run usage recorded against each run's conversation | 12 rows (one per cold/warm run); figures are the harness `ceil(chars/4)` estimates and the recorded model label says so — no LLM bill is claimed |
| Self-learning (`selflearning_status`) | Datapack context-quality check after the traced run | Returned quality over 10 searches with an `add_context` to-do (recorded in the evidence file) |
| Sharing | One datapack shared by all three agents and across sessions/models | Cold team (ana/bimo/citra) and warm team (dodi/eka/fajar) share the datapack; warm hits came from the other team's promotions |
| Postgres in context | **Not available**: the live MCP surface (49 tools, `tools/list` 12 Dec 2026) exposes no Postgres/SQL tool, so structured incident rows are kept as the `patches.json` artifact + memory metadata instead | Verified by enumerating `tools/list`; no Postgres claim is made anywhere in this repo |

> Status note (honest): the live Meko runs below were executed on
> 12 Dec 2026 against the real datapack (`"backend": "meko"` in
> `bench/results.json`): 6 `memory_add` + 6 `memory_promote`, the warm
> arm retrieved all 6 fixes from shared knowledge, and a traced re-run
> (`--reuse-promoted --trace`) recorded 12 conversations / 36 messages /
> 12 token-usage rows, stored `results.json` + `patches.json` as
> artifacts, and uploaded the runbook to the knowledge base — ids,
> hashes, and tool-call counts are in `bench/trace_evidence.json`
> (presigned URLs and datapack/user ids redacted). Token figures are still
> context-assembly estimates (`ceil(chars/4)`, both arms) and LLM-call
> counts encode the two strategies — this harness makes no LLM call, so
> nothing here is presented as a measured LLM bill. A local simulated
> memory with the same interface remains available for key-free runs and
> labels itself `"backend": "local-simulation"`.

## Benchmark

**Method.** Six realistic recurring incidents (pagination off-by-one,
timezone-naive expiry, retry double-charge, cache stampede, CSV leading
zeros, WebSocket reconnect storm). Each is solved cold once (fix promoted to
shared memory), then solved again from a fresh, empty context in two arms:

- **Baseline** — no memory: repo context stuffed into the prompt, full
  re-investigation (triage → hypothesise → patch → verify).
- **Warm** — shared memory: search shared knowledge first, apply the retrieved
  fix, verify.

Recorded per arm: prompt/completion/total tokens, LLM calls, wall time,
memory hits, and pass/fail — pass means the applied fix passes an executable
check of the corrected logic, at equal fix quality in both arms. Token
counts in simulation mode are estimates (`ceil(chars/4)`, identical heuristic
both arms) of the context each strategy must carry; wall time in simulation
mode is harness CPU time, not LLM latency. The report also includes the
amortised two-solve total, because memory is not free: the cold solve pays
full price once.

**Results — live Meko run, 12 Dec 2026** (`bench/results.json`,
`"backend": "meko"`). Cold first solve: 12,659 est. tokens / 25 strategy
LLM calls, then each fix was written with `memory_add` and promoted with
`memory_promote` into shared knowledge (datapack `collective_memory_count`
= 6, verified via `datapack_describe`). The warm arm then retrieved the
correct promoted fix for every incident from a fresh, empty context.

| Metric (6 incidents, 2nd solve) | Baseline (no memory) | Warm (shared memory) | Saved |
|---|---|---|---|
| Total tokens (est.) | 12,663 | 1,210 | 90.4% |
| Prompt tokens (est.) | 12,136 | 1,027 | 91.5% |
| Completion tokens (est.) | 527 | 183 | 65.3% |
| LLM calls (strategy) | 25 | 12 | 52.0% |
| Wall time | 0.0002 s (harness CPU, no LLM) | 2.64 s (incl. 6 real Meko searches, ~0.44 s each) | not comparable — see note |
| Memory hits | 0 / 6 (by construction) | 6 / 6 | — |
| Fix pass rate | 6 / 6 | 6 / 6 | — |

Amortised over both solves, memory still wins: 13,869 vs 25,322 est.
tokens and 37 vs 50 strategy LLM calls — the cold solve pays full price
once, every repeat is ~10x cheaper in context.

**Live-integration finding worth knowing:** promoted memories are evicted
from the private mem0 store into the datapack knowledge base, and in our
live test `context_search` returned an empty `knowledge_base` bucket for
those promoted fixes (also with `force_source="knowledge_base"`), while
`knowledgebase_search` returned the correct chunk for all 6 incidents
(top rerank score 0.998 on the spot-checked incident). The warm agent
therefore searches `knowledgebase_search`; `context_search` remains the
right first call for unpromoted memory/conversation context. Promoted
memories also cannot be deleted (`memory_is_promoted`), so re-running the
benchmark against the same datapack should use `--reuse-promoted` instead
of re-adding duplicates.

Raw output lands in `bench/results.json` (schema and caveats are documented
in `bench/run_bench.py` and `docs/ARCHITECTURE.md`).

## Setup

Requirements: Python 3.11+. The benchmark's local simulation has **no
dependencies**.

```bash
git clone https://github.com/zynthlabsio/never-solve-it-twice.git
cd never-solve-it-twice
cp .env.example .env   # then fill in your keys — never commit .env
```

Run the benchmark (local simulated memory, no keys needed):

```bash
python3 bench/run_bench.py
```

Run it against Meko once the client is integrated and `.env` is filled:

```bash
python3 bench/run_bench.py --memory meko
# already promoted the fixes once? search them without duplicating:
python3 bench/run_bench.py --memory meko --reuse-promoted
# full trace: conversations + token usage + artifacts + runbook KB upload
python3 bench/run_bench.py --memory meko --reuse-promoted --trace
```

If the Meko client or key is unavailable, the runner falls back to the local
simulation, prints a warning, and records `"backend": "local-simulation"`
plus the fallback reason in `bench/results.json`. It never silently presents
simulated numbers as Meko results.

### Environment variables

See [`.env.example`](.env.example). In short: `MEKO_API_KEY` (from Meko
Settings → API Keys), `MEKO_ENDPOINT` (default `https://mcp.mekodata.ai/mcp`),
`MEKO_DATAPACK_ID`, and the LLM gateway settings (`LLM_BASE_URL`,
`LLM_API_KEY`, `LLM_MODEL`) for the agent harness. Keys live only in `.env`
(mode 600), never in code or git.

## Repository layout

```
src/       agents.py (triage / fix / verify), meko_client.py (MCP, streamable HTTP),
           meko_trace.py (conversations / artifacts / token tracking / KB upload)
scenarios/ recurring-incident definitions (buggy code + tests per incident)
bench/     run_bench.py + results.json + patches.json + trace_evidence.json
docs/      ARCHITECTURE.md — design, memory policy, benchmark validity
           RUNBOOK.md — incident runbook uploaded to the Meko knowledge base
tests/     harness tests
```

## License

[MIT](LICENSE)
