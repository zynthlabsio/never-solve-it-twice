"""Never Solve It Twice — 3-agent support harness (ContextCon).

Team: TriageAgent -> FixAgent -> VerifyAgent, sharing one memory backend.

Honesty notes (read before quoting numbers):
- The default solver is DETERMINISTIC, not an LLM. Cold investigation matches
  the failing source against a small repair playbook (pattern markers ->
  patch), the way a runbook would. ``llm_calls`` is therefore 0 and token
  figures are *context-size estimates* (chars/4), not billed LLM tokens.
- ``OpenAICompatibleGateway`` is an optional adapter for a free gateway
  (env-configured, non-sensitive data only). It is NOT used by the default
  path and has not been exercised against a live gateway in this build;
  wiring it in is a later step, and results must be re-measured then.
- ``InMemorySharedMemory`` is a local stand-in so the harness runs offline.
  It is NOT Meko. The Meko client (separate module) only has to implement
  the ``SharedMemory`` protocol below to replace it.

Cold vs warm:
- Cold: triage reads the incident, runs the tests, reads the source, matches
  a repair pattern; fix applies the patch; verify re-runs tests; on pass the
  verified fix is promoted to shared memory.
- Warm: a *different* team with empty local context searches shared memory
  FIRST. On a hit it applies the retrieved patch directly (no source read,
  no pattern matching) and verifies. On a miss it falls back to the cold path.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Protocol

# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Incident:
    id: str
    title: str
    symptom: str
    error_signature: str
    tags: tuple[str, ...]
    recurrence: str  # how the same bug realistically comes back
    scenario_dir: Path

    @classmethod
    def load(cls, scenario_dir: Path) -> "Incident":
        data = json.loads((scenario_dir / "incident.json").read_text())
        return cls(
            id=data["id"],
            title=data["title"],
            symptom=data["symptom"],
            error_signature=data["error_signature"],
            tags=tuple(data["tags"]),
            recurrence=data["recurrence"],
            scenario_dir=scenario_dir,
        )


def load_incidents(scenarios_dir: Path) -> list[Incident]:
    return [
        Incident.load(d)
        for d in sorted(scenarios_dir.iterdir())
        if d.is_dir() and (d / "incident.json").exists()
    ]


@dataclass(frozen=True)
class Patch:
    """Exact textual replacements against buggy.py (old -> new)."""

    replacements: tuple[tuple[str, str], ...]
    summary: str

    def apply_to(self, source: str) -> str:
        for old, new in self.replacements:
            if old not in source:
                raise PatchMismatch(f"patch anchor not found: {old!r}")
            source = source.replace(old, new, 1)
        return source

    def to_dict(self) -> dict:
        return {"replacements": [list(r) for r in self.replacements],
                "summary": self.summary}

    @classmethod
    def from_dict(cls, data: dict) -> "Patch":
        return cls(tuple(tuple(r) for r in data["replacements"]), data["summary"])


class PatchMismatch(RuntimeError):
    pass


@dataclass
class Diagnosis:
    pattern: str
    root_cause: str
    patch: Patch
    actions: list[str] = field(default_factory=list)  # investigation steps
    context_chars: int = 0


@dataclass
class Verification:
    passed: bool
    tests_run: int
    output: str


@dataclass
class SharedMemoryEntry:
    incident_id: str
    symptom: str
    error_signature: str
    tags: tuple[str, ...]
    diagnosis_pattern: str
    root_cause: str
    patch: Patch
    verified_by: str
    source_agents: tuple[str, ...]
    promoted: bool = False

    def searchable_text(self) -> str:
        return " ".join([self.symptom, self.error_signature,
                         self.diagnosis_pattern, *self.tags])

    def to_dict(self) -> dict:
        d = asdict(self)
        d["patch"] = self.patch.to_dict()
        return d


class SharedMemory(Protocol):
    """What the Meko client must implement to plug into this harness."""

    def search(self, query: str, limit: int = 3) -> list[SharedMemoryEntry]: ...
    def add(self, entry: SharedMemoryEntry) -> None: ...
    def promote(self, incident_id: str) -> None: ...


_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> set[str]:
    return set(_TOKEN.findall(text.lower()))


class InMemorySharedMemory:
    """Offline stand-in for shared memory (NOT Meko). Token-overlap search."""

    def __init__(self) -> None:
        self._entries: list[SharedMemoryEntry] = []

    def add(self, entry: SharedMemoryEntry) -> None:
        self._entries.append(entry)

    def promote(self, incident_id: str) -> None:
        for e in self._entries:
            if e.incident_id == incident_id:
                e.promoted = True

    def search(self, query: str, limit: int = 3) -> list[SharedMemoryEntry]:
        q = _tokens(query)
        scored = []
        for e in self._entries:
            if not e.promoted:
                continue  # only verified+promoted fixes are shared
            overlap = len(q & _tokens(e.searchable_text()))
            if overlap >= 3:
                scored.append((overlap, e))
        scored.sort(key=lambda s: -s[0])
        return [e for _, e in scored[:limit]]


# --------------------------------------------------------------------------
# Repair playbook — the deterministic "reasoning" of the cold path.
# Patterns are matched on source markers + symptom, never on incident id,
# so a variant of the same bug class matches the same repair.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RepairPattern:
    name: str
    markers: tuple[str, ...]  # all must appear in the buggy source
    root_cause: str
    patch: Patch


REPAIR_PLAYBOOK: tuple[RepairPattern, ...] = (
    RepairPattern(
        name="pagination-off-by-one",
        markers=("items[start:end - 1]",),
        root_cause="Slice end is exclusive in Python; subtracting 1 drops the "
                   "last item of every page.",
        patch=Patch((("return items[start:end - 1]", "return items[start:end]"),),
                    "Remove the -1 from the page slice end."),
    ),
    RepairPattern(
        name="timezone-stripped-expiry",
        markers=(".replace(tzinfo=None)",),
        root_cause="Stripping tzinfo compares wall-clock times from different "
                   "timezones, so tokens expire hours early/late.",
        patch=Patch(
            (("    expires_at = (issued_at + timedelta(minutes=ttl_minutes))"
              ".replace(tzinfo=None)\n"
              "    return now.replace(tzinfo=None) < expires_at",
              "    expires_at = issued_at + timedelta(minutes=ttl_minutes)\n"
              "    return now < expires_at"),),
            "Compare timezone-aware datetimes directly; never strip tzinfo."),
    ),
    RepairPattern(
        name="mutable-default-shared-state",
        markers=("def __init__(self, items=[]):",),
        root_cause="A mutable default argument is created once and shared by "
                   "every instance, leaking items between users' carts.",
        patch=Patch(
            (("    def __init__(self, items=[]):\n        self.items = items",
              "    def __init__(self, items=None):\n"
              "        self.items = list(items) if items else []"),),
            "Default to None and copy any provided list."),
    ),
    RepairPattern(
        name="missing-idempotency-dedup",
        markers=("def charge(self, amount_cents, idempotency_key):",
                 "self.charges.append(receipt)"),
        root_cause="The idempotency key is accepted but never checked, so a "
                   "retried payment charges the customer twice.",
        patch=Patch(
            (("        self.charges = []",
              "        self.charges = []\n        self._by_key = {}"),
             ("    def charge(self, amount_cents, idempotency_key):\n"
              "        receipt =",
              "    def charge(self, amount_cents, idempotency_key):\n"
              "        if idempotency_key in self._by_key:\n"
              "            return self._by_key[idempotency_key]\n"
              "        receipt ="),
             ("        self.charges.append(receipt)\n        return receipt",
              "        self.charges.append(receipt)\n"
              "        self._by_key[idempotency_key] = receipt\n"
              "        return receipt")),
            "Return the original receipt when the idempotency key repeats."),
    ),
    RepairPattern(
        name="cache-key-missing-tenant",
        markers=("if key in self._cache:",),
        root_cause="The cache key omits tenant_id, so one tenant is served "
                   "another tenant's cached config.",
        patch=Patch(
            (("        if key in self._cache:\n            return self._cache[key]\n"
              "        value = loader(tenant_id, key)\n"
              "        self._cache[key] = value",
              "        cache_key = (tenant_id, key)\n"
              "        if cache_key in self._cache:\n"
              "            return self._cache[cache_key]\n"
              "        value = loader(tenant_id, key)\n"
              "        self._cache[cache_key] = value"),),
            "Include tenant_id in the cache key."),
    ),
    RepairPattern(
        name="float-money-truncation",
        markers=("int(sum(", "* 100)"),
        root_cause="Binary floats make e.g. 19.99*3*100 = 5996.99..., and "
                   "int() truncates a cent off the invoice.",
        patch=Patch(
            (("    return int(sum(price * qty for price, qty in lines) * 100)",
              "    total = sum(Decimal(str(price)) * qty for price, qty in lines)\n"
              "    return int((total * 100).quantize(Decimal('1'), "
              "rounding=ROUND_HALF_UP))"),),
            "Compute money with Decimal and round half-up to cents."),
    ),
)


# --------------------------------------------------------------------------
# Optional free-gateway adapter (NOT used by default; see module docstring)
# --------------------------------------------------------------------------


class OpenAICompatibleGateway:
    """Minimal chat client for an OpenAI-compatible free gateway.

    Configured only via env: CONTEXTON_LLM_BASE_URL, CONTEXTON_LLM_MODEL,
    CONTEXTON_LLM_API_KEY. Send non-sensitive data only. ``transport`` is
    injectable for tests; the default uses ``requests`` when available.
    """

    def __init__(self, transport: Callable[[dict], dict] | None = None):
        self.base_url = os.environ.get("CONTEXTON_LLM_BASE_URL", "")
        self.model = os.environ.get("CONTEXTON_LLM_MODEL", "")
        self._transport = transport

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.model)

    def explain(self, prompt: str) -> str:
        if self._transport is None and not self.configured:
            raise RuntimeError(
                "gateway not configured (CONTEXTON_LLM_BASE_URL/MODEL unset); "
                "deterministic solver is the default path")
        payload = {"model": self.model or "unset",
                   "messages": [{"role": "user", "content": prompt}]}
        if self._transport is not None:
            data = self._transport(payload)
        else:
            import requests  # local import: optional dependency

            resp = requests.post(
                f"{self.base_url.rstrip('/')}/chat/completions",
                json=payload,
                headers={"Authorization":
                         f"Bearer {os.environ.get('CONTEXTON_LLM_API_KEY', '')}"},
                timeout=60)
            resp.raise_for_status()
            data = resp.json()
        return data["choices"][0]["message"]["content"]


# --------------------------------------------------------------------------
# The three agents
# --------------------------------------------------------------------------


def run_tests(workspace: Path) -> Verification:
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", str(workspace),
         "-p", "test_*.py"],
        capture_output=True, text=True, timeout=60, cwd=workspace)
    out = proc.stdout + proc.stderr
    m = re.search(r"Ran (\d+) test", out)
    return Verification(passed=proc.returncode == 0,
                        tests_run=int(m.group(1)) if m else 0, output=out)


class TriageAgent:
    def __init__(self, name: str):
        self.name = name

    def investigate(self, incident: Incident, workspace: Path) -> Diagnosis:
        actions, context = [], 0
        actions.append("read incident report")
        context += len(incident.symptom) + len(incident.error_signature)

        before = run_tests(workspace)
        actions.append(f"run tests (failing: {not before.passed})")
        context += len(before.output)

        source = (workspace / "buggy.py").read_text()
        actions.append("read source buggy.py")
        context += len(source)

        for pattern in REPAIR_PLAYBOOK:
            if all(marker in source for marker in pattern.markers):
                actions.append(f"match repair pattern: {pattern.name}")
                return Diagnosis(pattern.name, pattern.root_cause,
                                 pattern.patch, actions, context)
        raise LookupError(f"no repair pattern matched incident {incident.id}")


class FixAgent:
    def __init__(self, name: str):
        self.name = name

    def apply(self, workspace: Path, patch: Patch) -> None:
        target = workspace / "buggy.py"
        target.write_text(patch.apply_to(target.read_text()))


class VerifyAgent:
    def __init__(self, name: str):
        self.name = name

    def verify(self, workspace: Path) -> Verification:
        return run_tests(workspace)


# --------------------------------------------------------------------------
# Harness: one incident, cold or warm; and the cold->warm pair
# --------------------------------------------------------------------------


@dataclass
class IncidentRun:
    incident_id: str
    mode: str  # "cold" | "warm"
    agents: tuple[str, str, str]  # triage, fix, verify names
    passed: bool
    tests_run: int
    memory_hit: bool
    investigation_steps: int
    context_chars: int
    estimated_tokens: int  # chars/4 estimate, NOT billed tokens
    llm_calls: int  # 0 for the deterministic solver
    wall_seconds: float
    actions: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


COLD_TEAM = ("triage-ana", "fix-bimo", "verify-citra")
WARM_TEAM = ("triage-dodi", "fix-eka", "verify-fajar")


class SupportHarness:
    def __init__(self, memory: SharedMemory):
        self.memory = memory

    def run_incident(self, incident: Incident, workspace: Path,
                     team: tuple[str, str, str], mode: str) -> IncidentRun:
        if mode not in ("cold", "warm"):
            raise ValueError(mode)
        triage, fix, verify = (TriageAgent(team[0]), FixAgent(team[1]),
                               VerifyAgent(team[2]))
        start = time.perf_counter()
        actions: list[str] = []
        memory_hit = False
        context_chars = 0
        diagnosis: Diagnosis | None = None

        if mode == "warm":
            # Search shared memory BEFORE reading any source: this is the
            # whole point — the warm team starts with empty local context.
            query = f"{incident.symptom} {incident.error_signature} " \
                    f"{' '.join(incident.tags)}"
            hits = self.memory.search(query)
            actions.append(f"search shared memory ({len(hits)} hit(s))")
            if hits:
                entry = hits[0]
                memory_hit = True
                context_chars += len(json.dumps(entry.to_dict()))
                diagnosis = Diagnosis(entry.diagnosis_pattern, entry.root_cause,
                                      entry.patch, actions, context_chars)
                actions.append(
                    f"reuse promoted fix from {entry.source_agents} "
                    f"(verified by {entry.verified_by})")

        if diagnosis is None:  # cold path, or warm miss fallback
            diagnosis = triage.investigate(incident, workspace)
            actions = diagnosis.actions
            context_chars = diagnosis.context_chars

        fix.apply(workspace, diagnosis.patch)
        actions.append(f"apply patch: {diagnosis.patch.summary}")
        result = verify.verify(workspace)
        actions.append(f"verify: {result.tests_run} tests, "
                       f"{'pass' if result.passed else 'FAIL'}")

        if mode == "cold" and result.passed:
            self.memory.add(SharedMemoryEntry(
                incident_id=incident.id, symptom=incident.symptom,
                error_signature=incident.error_signature, tags=incident.tags,
                diagnosis_pattern=diagnosis.pattern,
                root_cause=diagnosis.root_cause, patch=diagnosis.patch,
                verified_by=verify.name, source_agents=team))
            self.memory.promote(incident.id)
            actions.append("promote verified fix to shared memory")

        investigation = [a for a in actions
                         if not a.startswith(("apply patch", "verify:",
                                              "promote"))]
        return IncidentRun(
            incident_id=incident.id, mode=mode, agents=team,
            passed=result.passed, tests_run=result.tests_run,
            memory_hit=memory_hit, investigation_steps=len(investigation),
            context_chars=context_chars,
            estimated_tokens=math.ceil(context_chars / 4), llm_calls=0,
            wall_seconds=round(time.perf_counter() - start, 3),
            actions=actions)

    def run_pair(self, incident: Incident,
                 work_root: Path) -> tuple[IncidentRun, IncidentRun]:
        """Same incident twice: cold (team A), then warm (different team B).

        Both runs start from a fresh copy of the buggy scenario repo.
        """
        assert not set(COLD_TEAM) & set(WARM_TEAM), "teams must differ"
        runs = []
        for mode, team in (("cold", COLD_TEAM), ("warm", WARM_TEAM)):
            workspace = work_root / incident.id / mode
            if workspace.exists():
                shutil.rmtree(workspace)
            shutil.copytree(incident.scenario_dir, workspace,
                            ignore=shutil.ignore_patterns("__pycache__"))
            runs.append(self.run_incident(incident, workspace, team, mode))
        return runs[0], runs[1]


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    incidents = load_incidents(root / "scenarios")
    harness = SupportHarness(InMemorySharedMemory())
    all_runs: list[IncidentRun] = []
    with tempfile.TemporaryDirectory(prefix="contextcon-") as tmp:
        for incident in incidents:
            cold, warm = harness.run_pair(incident, Path(tmp))
            all_runs += [cold, warm]
            print(f"{incident.id:38} cold: pass={cold.passed} "
                  f"steps={cold.investigation_steps} "
                  f"~tok={cold.estimated_tokens} | "
                  f"warm: pass={warm.passed} hit={warm.memory_hit} "
                  f"steps={warm.investigation_steps} "
                  f"~tok={warm.estimated_tokens}")
    ok = all(r.passed for r in all_runs) and \
        all(r.memory_hit for r in all_runs if r.mode == "warm")
    print(json.dumps({"all_passed": ok,
                      "runs": [r.to_dict() for r in all_runs]}, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
