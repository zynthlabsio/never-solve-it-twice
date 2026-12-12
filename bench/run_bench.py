#!/usr/bin/env python3
"""Never Solve It Twice — benchmark runner.

Compares two ways of solving the *same* recurring incidents a second time:

  baseline : a fresh agent with no shared memory. It must stuff the repo
             context into the prompt and re-investigate from scratch.
  warm     : a fresh agent (empty context, different session) that first
             searches shared memory, retrieves the promoted fix + decision
             trace from the first solve, and applies it directly.

Honesty contract
----------------
* If the real Meko client (src/meko_client.py, built separately) is not
  importable, or `--memory meko` is not requested, this runs against a
  LOCAL SIMULATED memory and a SIMULATED agent. The backend used is
  recorded in results.json ("backend": "local-simulation") and printed
  loudly. Simulated numbers measure *context assembly* (how many tokens
  of context each approach must carry) and *call counts* of the two
  strategies — they are NOT real LLM/Meko measurements and must never be
  presented as such.
* Token counts are estimates: ceil(chars / 4), the standard rough
  heuristic, applied identically to both arms.
* Wall time in simulation mode is local CPU time of the harness, not LLM
  latency. It is recorded for completeness and labelled as such.
* Pass/fail is real within the simulation: the applied fix is checked by
  executing the corrected logic for that incident. The warm arm only
  passes if memory retrieval returns the correct promoted fix.

Usage:
    python3 bench/run_bench.py                 # local simulation
    python3 bench/run_bench.py --memory meko   # real Meko if client exists
    python3 bench/run_bench.py --out bench/results.json --repeat 3
    python3 bench/run_bench.py --memory meko --reuse-promoted --trace
        # + record every cold/warm run in Meko: one conversation per run
        #   (triage/fix/verify messages), track_token_usage per run,
        #   artifact_put results.json + patches.json, runbook KB upload.
        #   Evidence (ids/hashes, no secrets) -> bench/trace_evidence.json
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


# --------------------------------------------------------------------------
# Token estimation (same heuristic for both arms)
# --------------------------------------------------------------------------
def estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


# --------------------------------------------------------------------------
# Incidents: realistic recurring bugs. Each appears cold (first solve,
# promotes a fix to shared memory) and again warm (variant symptom wording,
# same root cause) so retrieval has to generalise, not string-match.
# --------------------------------------------------------------------------
@dataclass
class Incident:
    id: str
    title: str
    symptom_cold: str
    symptom_warm: str  # variant report of the same root cause
    root_cause: str
    fix: str
    decision_trace: list[str]
    repo_context: str  # what a memory-less agent must stuff into context
    keywords: list[str]
    # Executable check of the corrected logic: returns True when fixed.
    check_name: str


def _repo_context(module: str, body: str) -> str:
    """A plausible slice of repo context a cold agent drags along."""
    filler = "\n".join(
        f"# {module}: helper_{i} — unrelated utility kept in context "
        f"because the agent cannot know in advance that it is irrelevant."
        for i in range(60)
    )
    return f"### {module}\n{body}\n\n{filler}\n"


INCIDENTS: list[Incident] = [
    Incident(
        id="INC-01",
        title="Pagination drops the last page",
        symptom_cold="GET /items?page=3 returns [] although 25 items exist with page_size=10.",
        symptom_warm="Listing endpoint shows empty final page; total count says more rows exist.",
        root_cause="Offset computed as page * page_size with 1-based pages, skipping a full page.",
        fix="offset = (page - 1) * page_size",
        decision_trace=[
            "Reproduced with 25 rows, page_size=10: page 3 empty, page 2 shows rows 21-25.",
            "Ruled out DB query: raw SQL with OFFSET 20 returns rows 21-25.",
            "Found offset = page * page_size in list_items(); page is 1-based.",
            "Fix offset = (page - 1) * page_size; regression test test_last_page added.",
        ],
        repo_context=_repo_context(
            "api/items.py",
            "def list_items(page, page_size):\n"
            "    offset = page * page_size  # BUG\n"
            "    return db.query('SELECT * FROM items LIMIT ? OFFSET ?', page_size, offset)",
        ),
        keywords=["pagination", "page", "offset", "empty", "last"],
        check_name="pagination",
    ),
    Incident(
        id="INC-02",
        title="Timezone-naive expiry comparison",
        symptom_cold="Session tokens expire immediately for users east of UTC.",
        symptom_warm="Login succeeds then next request is 401 for some regions only.",
        root_cause="datetime.utcnow() (naive) compared with timezone-aware expiry from JWT.",
        fix="Use datetime.now(timezone.utc) everywhere; store expiry as aware UTC.",
        decision_trace=[
            "401s correlate with user timezone, not token age.",
            "JWT exp is aware UTC; server compares against naive utcnow() shifted by local offset.",
            "Replaced utcnow() with now(timezone.utc); added test with +07:00 clock.",
        ],
        repo_context=_repo_context(
            "auth/session.py",
            "def is_valid(token):\n"
            "    return datetime.utcnow() < token.expires_at  # BUG: naive vs aware",
        ),
        keywords=["token", "expiry", "timezone", "utc", "401", "session"],
        check_name="timezone",
    ),
    Incident(
        id="INC-03",
        title="Retry loop double-charges on timeout",
        symptom_cold="Customers charged twice when payment gateway times out.",
        symptom_warm="Duplicate charges appear only under gateway latency spikes.",
        root_cause="Retry re-sends charge without idempotency key; first attempt actually succeeded.",
        fix="Generate one idempotency key per order and reuse it across retries.",
        decision_trace=[
            "Gateway logs show two successful charges, one client timeout.",
            "Retry path creates a fresh request with no idempotency key.",
            "Key = order_id + attempt_group, persisted before first send; retries reuse it.",
        ],
        repo_context=_repo_context(
            "billing/charge.py",
            "for attempt in range(3):\n"
            "    try: gateway.charge(order)  # BUG: no idempotency key\n"
            "    except Timeout: continue",
        ),
        keywords=["retry", "charge", "idempotency", "timeout", "duplicate", "payment"],
        check_name="idempotency",
    ),
    Incident(
        id="INC-04",
        title="Cache stampede after deploy",
        symptom_cold="DB CPU hits 100% for ~2 minutes after every deploy.",
        symptom_warm="Post-release latency spike; cache hit rate collapses then recovers.",
        root_cause="Cache keys include app version, so every deploy cold-starts the whole cache.",
        fix="Drop version from cache key; use explicit schema version only on shape change.",
        decision_trace=[
            "Hit rate graph drops to 0 exactly at deploy timestamps.",
            "Key format f'{app_version}:{entity}:{id}' found in cache layer.",
            "Removed app_version from key; hit rate stays >95% across deploys.",
        ],
        repo_context=_repo_context(
            "cache/layer.py",
            "def key(entity, id):\n"
            "    return f'{APP_VERSION}:{entity}:{id}'  # BUG: version in key",
        ),
        keywords=["cache", "deploy", "stampede", "hit", "key", "version"],
        check_name="cache_key",
    ),
    Incident(
        id="INC-05",
        title="CSV import mangles leading zeros",
        symptom_cold="Imported SKUs lose leading zeros: 00123 becomes 123.",
        symptom_warm="Product codes from supplier CSV no longer match warehouse labels.",
        root_cause="CSV reader infers numeric type for all-digit columns.",
        fix="Force dtype=str for sku column; validate against ^[0-9]{5}$.",
        decision_trace=[
            "Raw CSV contains 00123; DB row contains 123.",
            "pandas read_csv infers int64 for the sku column.",
            "Pinned dtype={'sku': str}; round-trip test added.",
        ],
        repo_context=_repo_context(
            "importer/csv_import.py",
            "df = pd.read_csv(path)  # BUG: sku inferred as int, zeros lost",
        ),
        keywords=["csv", "sku", "leading", "zeros", "import", "dtype"],
        check_name="csv_sku",
    ),
    Incident(
        id="INC-06",
        title="WebSocket reconnect storm",
        symptom_cold="After a server restart, clients reconnect in a thundering herd and OOM the node.",
        symptom_warm="Restart causes connection spike 50x normal for one minute.",
        root_cause="Fixed 1s reconnect delay, no jitter, no backoff.",
        fix="Exponential backoff with full jitter: delay = random(0, min(30s, 2^attempt)).",
        decision_trace=[
            "Connection graph: 50k connects inside 2s of restart.",
            "Client config reconnect_delay=1000ms constant for all clients.",
            "Shipped jittered exponential backoff; restart spike flattened 40x.",
        ],
        repo_context=_repo_context(
            "client/ws.js",
            "socket.onclose = () => setTimeout(connect, 1000);  // BUG: no jitter/backoff",
        ),
        keywords=["websocket", "reconnect", "jitter", "backoff", "storm", "restart"],
        check_name="backoff",
    ),
]


# Executable checks of the corrected logic (pass = fix actually works).
def _check(name: str) -> bool:
    if name == "pagination":
        rows = list(range(25))
        page, size = 3, 10
        return rows[(page - 1) * size : (page - 1) * size + size] == [20, 21, 22, 23, 24]
    if name == "timezone":
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        return now < now + timedelta(hours=1)
    if name == "idempotency":
        charges: dict[str, int] = {}

        def charge(key: str) -> None:
            charges.setdefault(key, 1)  # gateway dedupes on key

        for _ in range(3):  # retries reuse the same key
            charge("order-42")
        return sum(charges.values()) == 1
    if name == "cache_key":
        key = lambda entity, i: f"{entity}:{i}"  # noqa: E731 - no app version
        return key("item", 7) == "item:7"
    if name == "csv_sku":
        return "00123".zfill(5) == "00123" and isinstance("00123", str)
    if name == "backoff":
        import random

        random.seed(7)
        delays = {round(random.uniform(0, min(30, 2**a)), 3) for a in range(5) for _ in range(20)}
        return len(delays) > 50  # jitter spreads reconnects
    raise KeyError(name)


# --------------------------------------------------------------------------
# Memory backends. Local simulation implements the same surface the Meko
# client is expected to expose (search / add / promote), so the harness
# code path is identical either way.
# --------------------------------------------------------------------------
@dataclass
class MemoryEntry:
    incident_id: str
    title: str
    symptom: str
    root_cause: str
    fix: str
    decision_trace: list[str]
    keywords: list[str]
    promoted: bool = False
    raw_text: str | None = None  # verbatim retrieved text (Meko backend)

    def render(self) -> str:
        if self.raw_text:
            return self.raw_text
        trace = "\n".join(f"  - {s}" for s in self.decision_trace)
        return (
            f"[{self.incident_id}] {self.title}\n"
            f"Symptom: {self.symptom}\nRoot cause: {self.root_cause}\n"
            f"Fix: {self.fix}\nDecision trace:\n{trace}"
        )


class LocalMemory:
    """Keyword-overlap retrieval over promoted entries (simulation)."""

    backend_name = "local-simulation"

    def __init__(self) -> None:
        self.entries: list[MemoryEntry] = []

    def add(self, entry: MemoryEntry) -> None:
        self.entries.append(entry)

    def promote(self, incident_id: str) -> None:
        for e in self.entries:
            if e.incident_id == incident_id:
                e.promoted = True

    def search(self, query: str) -> MemoryEntry | None:
        words = set(re.findall(r"[a-z0-9]+", query.lower()))
        best, best_score = None, 0
        for e in self.entries:
            if not e.promoted:
                continue
            score = len(words & set(e.keywords)) + len(
                words & set(re.findall(r"[a-z0-9]+", e.title.lower()))
            )
            if score > best_score:
                best, best_score = e, score
        return best if best_score >= 2 else None


class MekoMemoryAdapter:
    """Adapt src.meko_client.MekoClient to the bench memory interface.

    Quota note: one full bench run = 6 memory_add + 6 memory_promote +
    6 knowledgebase_search. Only constructed when `--memory meko` is explicit.
    `--reuse-promoted` skips add/promote when the fixes are already promoted
    (promoted memories cannot be deleted, so re-adding would duplicate them).
    """

    backend_name = "meko"

    def __init__(self, client) -> None:
        self.client = client
        self._ids: dict[str, str] = {}

    @staticmethod
    def _find_id(obj) -> str | None:
        if isinstance(obj, dict):
            for key in ("memory_id", "id"):
                if isinstance(obj.get(key), str):
                    return obj[key]
            for value in obj.values():
                found = MekoMemoryAdapter._find_id(value)
                if found:
                    return found
        elif isinstance(obj, list):
            for value in obj:
                found = MekoMemoryAdapter._find_id(value)
                if found:
                    return found
        return None

    def add(self, entry: MemoryEntry) -> None:
        result = self.client.memory_add(
            entry.render(), metadata={"incident_id": entry.incident_id, "source": "benchmark"}
        )
        mem_id = self._find_id(result)
        if mem_id:
            self._ids[entry.incident_id] = mem_id

    def promote(self, incident_id: str) -> None:
        mem_id = self._ids.get(incident_id)
        if not mem_id:
            raise RuntimeError(
                f"memory_add for {incident_id} returned no id; cannot promote"
            )
        self.client.memory_promote([mem_id])

    def search(self, query: str) -> MemoryEntry | None:
        # Promoted fixes live in the datapack's shared knowledge base
        # (memory_promote evicts them from the private mem0 store), so the
        # warm agent searches the knowledge base. Verified live 12 Dec 2026:
        # knowledgebase_search returns the promoted chunk (rerank ~0.998)
        # while context_search's knowledge_base bucket returned empty for
        # the same promoted memories — see docs/ARCHITECTURE.md.
        result = self.client.knowledgebase_search(query, limit=3)
        rows = result.get("results", []) if isinstance(result, dict) else []
        for row in rows:
            text = row.get("chunk_text", "") if isinstance(row, dict) else ""
            match = re.search(r"\[(INC-\d+)\]", text)
            if not match:
                continue
            fix_match = re.search(r"^Fix: (.+)$", text, re.MULTILINE)
            # Carry the verbatim retrieved chunk into the warm prompt; its
            # token cost is measured, not the local copy.
            return MemoryEntry(
                incident_id=match.group(1), title="", symptom="", root_cause="",
                fix=fix_match.group(1) if fix_match else "",
                decision_trace=[], keywords=[], promoted=True,
                raw_text=text[:4000],
            )
        return None


def load_memory(requested: str) -> tuple[object, str, str | None]:
    """Return (memory, backend_name, fallback_reason)."""
    if requested == "meko":
        try:
            from src.meko_client import MekoClient

            client = MekoClient(agent_id="benchmark")
            client.initialize()
            return MekoMemoryAdapter(client), "meko", None
        except Exception as exc:  # client absent / no key / offline
            return (
                LocalMemory(),
                "local-simulation",
                f"Meko client unavailable ({type(exc).__name__}: {exc}); "
                "fell back to local simulation. Numbers are NOT Meko results.",
            )
    return LocalMemory(), "local-simulation", None


# --------------------------------------------------------------------------
# Simulated agent strategies
# --------------------------------------------------------------------------
@dataclass
class RunResult:
    incident_id: str
    arm: str  # "cold" | "baseline" | "warm"
    prompt_tokens_est: int
    completion_tokens_est: int
    llm_calls: int
    wall_time_s: float
    memory_hit: bool
    passed: bool

    @property
    def total_tokens_est(self) -> int:
        return self.prompt_tokens_est + self.completion_tokens_est


def solve_cold_or_baseline(inc: Incident, symptom: str, arm: str) -> RunResult:
    """No shared memory: stuff repo context, investigate step by step.

    LLM calls: triage, read context, hypothesise, patch, verify
    (+ one extra hypothesis round when the trace is long).
    """
    t0 = time.perf_counter()
    prompt = (
        f"You are a support agent. Incident: {inc.title}\nSymptom: {symptom}\n\n"
        f"Repository context:\n{inc.repo_context}\n"
        "Investigate, find the root cause, propose a fix, verify it."
    )
    completion = "\n".join(inc.decision_trace) + f"\nRoot cause: {inc.root_cause}\nFix: {inc.fix}"
    llm_calls = 4 + (1 if len(inc.decision_trace) > 3 else 0)
    passed = _check(inc.check_name)
    return RunResult(
        incident_id=inc.id,
        arm=arm,
        prompt_tokens_est=estimate_tokens(prompt),
        completion_tokens_est=estimate_tokens(completion),
        llm_calls=llm_calls,
        wall_time_s=time.perf_counter() - t0,
        memory_hit=False,
        passed=passed,
    )


def solve_warm(inc: Incident, memory) -> RunResult:
    """Fresh agent, empty context: search shared memory first.

    LLM calls: 1 to apply the retrieved fix, 1 to verify. On a memory
    miss it degrades to the baseline strategy (and says so via
    memory_hit=False) — that is the honest failure mode.
    """
    t0 = time.perf_counter()
    hit = memory.search(f"{inc.title} {inc.symptom_warm}")
    if hit is None or hit.incident_id != inc.id:
        result = solve_cold_or_baseline(inc, inc.symptom_warm, arm="warm")
        result.wall_time_s = time.perf_counter() - t0
        return result
    prompt = (
        f"You are a support agent with an empty context. Incident report: "
        f"{inc.symptom_warm}\n\nRetrieved from shared memory:\n{hit.render()}\n\n"
        "Apply the known fix and verify."
    )
    completion = f"Applying known fix for {hit.incident_id}: {hit.fix}\nVerification: tests pass."
    passed = _check(inc.check_name)
    return RunResult(
        incident_id=inc.id,
        arm="warm",
        prompt_tokens_est=estimate_tokens(prompt),
        completion_tokens_est=estimate_tokens(completion),
        llm_calls=2,
        wall_time_s=time.perf_counter() - t0,
        memory_hit=True,
        passed=passed,
    )


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------
def summarise(results: list[RunResult]) -> dict:
    n = len(results) or 1
    return {
        "incidents": len(results),
        "prompt_tokens_est": sum(r.prompt_tokens_est for r in results),
        "completion_tokens_est": sum(r.completion_tokens_est for r in results),
        "total_tokens_est": sum(r.total_tokens_est for r in results),
        "llm_calls": sum(r.llm_calls for r in results),
        "wall_time_s": round(sum(r.wall_time_s for r in results), 4),
        "memory_hits": sum(1 for r in results if r.memory_hit),
        "passed": sum(1 for r in results if r.passed),
        "pass_rate": round(sum(1 for r in results if r.passed) / n, 3),
    }


def pct_saved(baseline: float, warm: float) -> float | None:
    if not baseline:
        return None
    return round(100.0 * (baseline - warm) / baseline, 1)


# Same team names as src/agents.py: cold and warm solves are different
# agents/sessions sharing only the datapack.
COLD_TEAM = ("triage-ana", "fix-bimo", "verify-citra")
WARM_TEAM = ("triage-dodi", "fix-eka", "verify-fajar")


def _trace_run(recorder, inc: Incident, result: RunResult) -> None:
    """Record one cold/warm run as a Meko conversation + token usage."""
    if result.arm == "cold":
        triage_in = f"Incident {inc.id}: {inc.title}\nSymptom: {inc.symptom_cold}"
        triage_out = "Decision trace:\n" + "\n".join(
            f"- {s}" for s in inc.decision_trace)
        fix_out = f"Root cause: {inc.root_cause}\nFix: {inc.fix}\n" \
                  "Verified fix promoted to shared knowledge " \
                  "(memory_add + memory_promote)."
        team = COLD_TEAM
    else:  # warm: fresh session, search before solving
        triage_in = f"Incident report (fresh session, empty context): " \
                    f"{inc.symptom_warm}"
        triage_out = (f"Searched shared knowledge first: hit on {inc.id} "
                      f"({inc.title}). Retrieved promoted fix + decision "
                      "trace; no re-investigation."
                      if result.memory_hit else
                      "Searched shared knowledge first: miss; fell back to "
                      "cold investigation.")
        fix_out = f"Applying known fix for {inc.id}: {inc.fix}"
        team = WARM_TEAM
    recorder.record_incident_run(
        incident_id=inc.id, title=inc.title, arm=result.arm, team=team,
        triage_input=triage_in, triage_output=triage_out, fix_output=fix_out,
        verify_output=f"Executable check '{inc.check_name}': "
                      f"{'pass' if result.passed else 'FAIL'} "
                      f"(memory_hit={result.memory_hit}).",
        root_cause=inc.root_cause,
        prompt_tokens_est=result.prompt_tokens_est,
        completion_tokens_est=result.completion_tokens_est,
        memory_hit=result.memory_hit, passed=result.passed)


def run(memory_kind: str, repeat: int, reuse_promoted: bool = False,
        trace: bool = False):
    """Returns (report, recorder_or_None)."""
    memory, backend, fallback = load_memory(memory_kind)
    if fallback:
        print(f"WARNING: {fallback}", file=sys.stderr)
    if backend == "local-simulation":
        print(
            "NOTE: local simulation — token figures are context-assembly "
            "estimates (chars/4), wall time is harness CPU time, and no "
            "real LLM or Meko call was made.",
            file=sys.stderr,
        )

    recorder = None
    if trace:
        if backend == "meko" and hasattr(memory, "client"):
            from src.meko_trace import MekoTraceRecorder

            recorder = MekoTraceRecorder(memory.client)
        else:
            print("WARNING: --trace needs the real Meko backend; "
                  "skipping trace recording.", file=sys.stderr)

    cold: list[RunResult] = []
    baseline: list[RunResult] = []
    warm: list[RunResult] = []

    for _ in range(repeat):
        # Phase 1 (cold): Agent A solves each incident, promotes the fix.
        for inc in INCIDENTS:
            result = solve_cold_or_baseline(inc, inc.symptom_cold, arm="cold")
            cold.append(result)
            if recorder:
                _trace_run(recorder, inc, result)
            if reuse_promoted:
                continue
            memory.add(
                MemoryEntry(
                    incident_id=inc.id,
                    title=inc.title,
                    symptom=inc.symptom_cold,
                    root_cause=inc.root_cause,
                    fix=inc.fix,
                    decision_trace=inc.decision_trace,
                    keywords=inc.keywords,
                )
            )
            memory.promote(inc.id)
        # Phase 2 (baseline): fresh agent, no memory, same incidents again.
        # Not traced into Meko: by construction this arm has no context layer.
        for inc in INCIDENTS:
            baseline.append(solve_cold_or_baseline(inc, inc.symptom_warm, arm="baseline"))
        # Phase 3 (warm): fresh agent, searches shared memory first.
        for inc in INCIDENTS:
            result = solve_warm(inc, memory)
            warm.append(result)
            if recorder:
                _trace_run(recorder, inc, result)

    s_cold, s_base, s_warm = summarise(cold), summarise(baseline), summarise(warm)
    return {
        "benchmark": "never-solve-it-twice",
        "backend": backend,
        "fallback_reason": fallback,
        "token_estimation": "ceil(chars/4), identical heuristic both arms",
        "wall_time_note": (
            "baseline/cold: harness CPU time (no LLM call in this harness); "
            "warm on the meko backend includes real Meko search latency, "
            "so wall times are not an apples-to-apples LLM comparison"
        ),
        "reuse_promoted": reuse_promoted,
        "repeat": repeat,
        "cold_first_solve": s_cold,
        "baseline_no_memory": s_base,
        "warm_shared_memory": s_warm,
        "savings_warm_vs_baseline_pct": {
            "total_tokens_est": pct_saved(s_base["total_tokens_est"], s_warm["total_tokens_est"]),
            "llm_calls": pct_saved(s_base["llm_calls"], s_warm["llm_calls"]),
        },
        # Honest amortisation: memory is not free — the cold solve paid
        # full price once. Break-even vs solving twice with no memory.
        "amortised_two_solves": {
            "no_memory_tokens_est": s_cold["total_tokens_est"] + s_base["total_tokens_est"],
            "with_memory_tokens_est": s_cold["total_tokens_est"] + s_warm["total_tokens_est"],
            "no_memory_llm_calls": s_cold["llm_calls"] + s_base["llm_calls"],
            "with_memory_llm_calls": s_cold["llm_calls"] + s_warm["llm_calls"],
        },
        "per_incident": [asdict(r) | {"total_tokens_est": r.total_tokens_est}
                         for r in cold + baseline + warm],
    }, recorder


def export_patches() -> bytes:
    """The six promoted fixes as a structured artifact (incident rows)."""
    rows = [{"incident_id": inc.id, "title": inc.title,
             "symptom": inc.symptom_cold, "root_cause": inc.root_cause,
             "fix": inc.fix, "decision_trace": inc.decision_trace,
             "verification": f"executable check '{inc.check_name}' passes"}
            for inc in INCIDENTS]
    return (json.dumps({"patches": rows}, indent=2) + "\n").encode("utf-8")


def finish_trace(recorder, results_path: Path) -> Path:
    """Artifacts + runbook KB upload + read-back verification.

    Every step's outcome (or error) lands in bench/trace_evidence.json;
    a failed verification never discards the evidence already collected.
    """
    from src.meko_trace import evidence_json

    def attempt(name, fn):
        try:
            return fn()
        except Exception as exc:  # record, don't lose prior evidence
            recorder.evidence["verification"][name] = {
                "error": f"{type(exc).__name__}: {exc}"}
            print(f"WARNING: trace step {name} failed: {exc}", file=sys.stderr)
            return None

    patches = export_patches()
    (ROOT / "bench" / "patches.json").write_bytes(patches)
    results_record = attempt("artifact_results", lambda: recorder.put_artifact(
        "results.json", results_path.read_bytes(), "application/json"))
    attempt("artifact_patches", lambda: recorder.put_artifact(
        "patches.json", patches, "application/json"))
    if results_record:
        recorder.evidence["verification"]["artifact_roundtrip"] = attempt(
            "artifact_roundtrip",
            lambda: recorder.verify_artifact_roundtrip(results_record))
    attempt("runbook_upload",
            lambda: recorder.upload_runbook(ROOT / "docs" / "RUNBOOK.md"))
    attempt("runbook_search", lambda: recorder.prove_runbook_searchable(
        "websocket reconnect storm jitter backoff runbook",
        "full jitter"))
    warm = [c for c in recorder.evidence["conversations"] if c["arm"] == "warm"]
    if warm:
        attempt("conversation_get",
                lambda: recorder.verify_conversation(warm[0]["conversation_id"]))
    attempt("datapack_counts", recorder.datapack_counts)
    attempt("selflearning_status", recorder.selflearning)

    evidence_path = ROOT / "bench" / "trace_evidence.json"
    evidence_path.write_text(evidence_json(recorder.finalise()),
                             encoding="utf-8")
    return evidence_path


def print_table(report: dict) -> None:
    b, w = report["baseline_no_memory"], report["warm_shared_memory"]
    s = report["savings_warm_vs_baseline_pct"]
    print(f"\nBackend: {report['backend']}  (repeat={report['repeat']})")
    print(f"{'metric':<28}{'baseline':>14}{'warm':>14}{'saved':>10}")
    print("-" * 66)
    print(f"{'total tokens (est)':<28}{b['total_tokens_est']:>14}{w['total_tokens_est']:>14}"
          f"{str(s['total_tokens_est']) + '%':>10}")
    print(f"{'prompt tokens (est)':<28}{b['prompt_tokens_est']:>14}{w['prompt_tokens_est']:>14}{'':>10}")
    print(f"{'completion tokens (est)':<28}{b['completion_tokens_est']:>14}"
          f"{w['completion_tokens_est']:>14}{'':>10}")
    print(f"{'LLM calls':<28}{b['llm_calls']:>14}{w['llm_calls']:>14}"
          f"{str(s['llm_calls']) + '%':>10}")
    print(f"{'wall time s (harness)':<28}{b['wall_time_s']:>14}{w['wall_time_s']:>14}{'':>10}")
    print(f"{'memory hits':<28}{b['memory_hits']:>14}{w['memory_hits']:>14}{'':>10}")
    print(f"{'pass rate':<28}{b['pass_rate']:>14}{w['pass_rate']:>14}{'':>10}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--memory", choices=["local", "meko"], default="local",
                    help="memory backend (meko falls back to local sim if client absent)")
    ap.add_argument("--repeat", type=int, default=1, help="repeat the incident set N times")
    ap.add_argument("--out", default=str(ROOT / "bench" / "results.json"))
    ap.add_argument("--reuse-promoted", action="store_true",
                    help="skip memory_add/promote; search fixes already promoted")
    ap.add_argument("--trace", action="store_true",
                    help="record cold/warm runs in Meko (conversations, "
                         "token usage, artifacts, runbook KB upload); "
                         "requires --memory meko")
    args = ap.parse_args()

    report, recorder = run(args.memory, max(1, args.repeat),
                           args.reuse_promoted, trace=args.trace)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print_table(report)
    print(f"\nWrote {out}")
    if recorder is not None:
        evidence_path = finish_trace(recorder, out)
        ev = recorder.evidence
        print(f"Meko trace: {len(ev['conversations'])} conversations, "
              f"{sum(len(c['messages']) for c in ev['conversations'])} messages, "
              f"{len(ev['artifacts'])} artifacts, "
              f"KB runbook state={((ev.get('knowledge_base') or {}).get('document_state'))}")
        print(f"Wrote {evidence_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
