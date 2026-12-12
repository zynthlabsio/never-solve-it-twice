"""Meko trace recorder — conversations, artifacts, token tracking, KB upload.

This is the layer that exercises the rest of the Meko context surface in the
harness (the memory surface lives in bench/run_bench.py's adapter):

- **Conversations**: one stored conversation per incident run
  (``conversation_create``, deduped by a deterministic ``session_id``), with
  three messages — triage, fix, verify — appended via
  ``conversation_add_message``. Each message carries a deterministic ``seed``
  so re-running the same session does not duplicate turns, and the phase
  agent name in metadata (``agent_id`` itself must match conversation_create).
- **Token tracking**: one ``track_token_usage`` per incident run, attributed
  to that run's conversation. Token figures are the harness's
  ``ceil(chars/4)`` context estimates (no LLM is called), and the recorded
  model name says so — nothing is presented as a billed LLM usage.
- **Artifacts**: ``artifact_put`` for the benchmark ``results.json`` and the
  exported patches; verified by an ``artifact_get`` round-trip whose bytes
  are hash-compared locally.
- **Knowledge base**: ``knowledgebase_upload_document`` for the runbook
  (multipart presigned upload, handled in meko_client), polled via
  ``knowledgebase_document_status``, then proven searchable with one
  ``knowledgebase_search``.

Quota discipline (Meko Free counters never reset): a full traced benchmark
run costs 12 conversations + 36 message turns + 12 token-usage rows +
2 artifact puts + 1 KB upload (+ status polls) + 1 search + 1 describe.
The recorder never retries a write; ``client.call_counts`` is copied into
the evidence file so spend is auditable. Presigned upload URLs/fields are
stripped from everything this module returns — they are one-shot
credentials and must never be committed.

The recorder talks to any object with the MekoClient method surface, so
tests drive it with an offline stub (tests/test_meko_trace.py).
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import date
from pathlib import Path
from typing import Any, Optional

# Honest model label for token rows: estimates, not a provider bill.
TOKEN_MODEL_LABEL = "deterministic-harness (ceil(chars/4) estimate, no LLM call)"

_SECRET_KEYS = {"url", "upload_url", "presigned_url", "fields"}


def _find_id(obj: Any, keys: tuple[str, ...] = ("conversation_id", "message_id",
                                               "content_hash", "id")) -> Optional[str]:
    if isinstance(obj, dict):
        for key in keys:
            if isinstance(obj.get(key), str) and obj[key]:
                return obj[key]
        for value in obj.values():
            found = _find_id(value, keys)
            if found:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _find_id(value, keys)
            if found:
                return found
    return None


def _sanitised(obj: Any) -> Any:
    """Deep-copy a tool response minus credential/identifier material.

    Drops presigned-URL fields and the datapack id, and redacts KB
    document keys (``<user>/<datapack>/<sha>/<file>``) to ``<sha>/<file>``
    so the evidence file is safe to commit to a public repo.
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in _SECRET_KEYS or k in ("datapack_id", "source_uri"):
                continue
            if k in ("key", "document_key", "document_name") \
                    and isinstance(v, str) and "/" in v:
                v = "/".join(v.split("/")[-2:])
            out[k] = _sanitised(v)
        return out
    if isinstance(obj, list):
        return [_sanitised(v) for v in obj]
    if isinstance(obj, str):
        # Belt and braces: user/datapack UUIDs embedded in any path-like
        # string become <id>; content hashes (64 hex) are kept.
        import re

        return re.sub(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            "<id>", obj) if "/" in obj else obj
    return obj


class MekoTraceRecorder:
    """Records incident runs into Meko and collects committable evidence."""

    def __init__(self, client: Any, *, session_date: Optional[str] = None) -> None:
        self.client = client
        self.session_date = session_date or date.today().isoformat()
        self.evidence: dict[str, Any] = {
            "session_date": self.session_date,
            "conversations": [],
            "artifacts": [],
            "knowledge_base": None,
            "verification": {},
        }

    # -- one incident run ---------------------------------------------------
    def record_incident_run(
        self,
        *,
        incident_id: str,
        title: str,
        arm: str,  # "cold" | "warm"
        team: tuple[str, str, str],  # triage, fix, verify agent names
        triage_input: str,
        triage_output: str,
        fix_output: str,
        verify_output: str,
        root_cause: str,
        prompt_tokens_est: int,
        completion_tokens_est: int,
        memory_hit: bool,
        passed: bool,
    ) -> dict[str, Any]:
        """Conversation + triage/fix/verify messages + token usage for a run."""
        session_id = f"never-solve-it-twice-{arm}-{incident_id}-{self.session_date}"
        created = self.client.conversation_create(
            session_id=session_id,
            title=f"{incident_id} {title} ({arm} solve)",
            metadata={"incident_id": incident_id, "arm": arm,
                      "team": list(team), "memory_hit": memory_hit,
                      "source": "never-solve-it-twice benchmark"},
        )
        conversation_id = _find_id(created, ("conversation_id", "id")) \
            or self.client.conversation_id

        phases = [
            ("triage", team[0], triage_input, triage_output,
             f"Root cause: {root_cause}"),
            ("fix", team[1], f"Apply the fix for {incident_id} ({arm} solve).",
             fix_output, None),
            ("verify", team[2],
             f"Verify the fix for {incident_id} passes its executable check.",
             verify_output, None),
        ]
        messages = []
        for phase, agent, inp, out, reasoning in phases:
            resp = self.client.conversation_add_message(
                conversation_id, inp, out,
                reasoning=reasoning,
                seed=f"{session_id}-{phase}",
                metadata={"phase": phase, "agent": agent,
                          "incident_id": incident_id, "arm": arm},
            )
            messages.append({"phase": phase, "agent": agent,
                             "message_id": _find_id(resp, ("message_id", "id"))})

        usage = self.client.track_token_usage(
            conversation_id,
            input_tokens=prompt_tokens_est,
            output_tokens=completion_tokens_est,
            model=TOKEN_MODEL_LABEL,
            name=f"{arm}-solve-{incident_id}",
            message_id=messages[-1]["message_id"],
        )
        record = {
            "incident_id": incident_id, "arm": arm, "team": list(team),
            "session_id": session_id, "conversation_id": conversation_id,
            "messages": messages,
            "token_usage": {
                "name": f"{arm}-solve-{incident_id}",
                "input_tokens_est": prompt_tokens_est,
                "output_tokens_est": completion_tokens_est,
                "total_tokens_est": prompt_tokens_est + completion_tokens_est,
                "model": TOKEN_MODEL_LABEL,
                "observation_id": _find_id(usage, ("id", "observation_id")),
                "response": _sanitised(usage),
            },
            "memory_hit": memory_hit, "passed": passed,
        }
        self.evidence["conversations"].append(record)
        return record

    # -- artifacts ------------------------------------------------------------
    def put_artifact(self, filename: str, content: bytes,
                     content_type: str) -> dict[str, Any]:
        resp = self.client.artifact_put(filename, content,
                                        content_type=content_type)
        record = {
            "filename": filename, "bytes": len(content),
            "sha256_local": hashlib.sha256(content).hexdigest(),
            "content_hash": _find_id(resp, ("content_hash", "hash", "id")),
            "response": _sanitised(resp),
        }
        self.evidence["artifacts"].append(record)
        return record

    def verify_artifact_roundtrip(self, record: dict[str, Any]) -> dict[str, Any]:
        """artifact_get the stored bytes back and hash-compare them."""
        content_hash = record.get("content_hash")
        if not content_hash:
            return {"filename": record["filename"], "verified": False,
                    "reason": "artifact_put returned no content_hash"}
        resp = self.client.artifact_get(content_hash)
        raw = _extract_artifact_bytes(resp)
        if raw is None:
            return {"filename": record["filename"], "verified": False,
                    "reason": "artifact_get returned no recognisable bytes",
                    "response_keys": sorted(resp.keys()) if isinstance(resp, dict) else type(resp).__name__}
        digest = hashlib.sha256(raw).hexdigest()
        return {"filename": record["filename"], "verified": digest == record["sha256_local"],
                "sha256_roundtrip": digest, "bytes_roundtrip": len(raw)}

    # -- knowledge base ---------------------------------------------------------
    def upload_runbook(self, path: Path, *, poll_seconds: float = 10.0,
                       max_polls: int = 12) -> dict[str, Any]:
        """Upload a runbook to the KB, poll indexing, prove it is searchable."""
        resp = self.client.knowledgebase_upload_document(path)
        record: dict[str, Any] = {
            "filename": path.name, "bytes": path.stat().st_size,
            "sha256_local": hashlib.sha256(path.read_bytes()).hexdigest(),
            "already_uploaded": bool(resp.get("already_uploaded")) if isinstance(resp, dict) else None,
            "upload_http_status": resp.get("_upload_status") if isinstance(resp, dict) else None,
            # full key embeds user+datapack ids; evidence keeps sha/file only
            "document_key": _sanitised({"key": resp.get("key")})["key"]
            if isinstance(resp, dict) else None,
            "response": _sanitised(resp),
        }
        status = None
        full_key = resp.get("key") if isinstance(resp, dict) else None
        if full_key:
            for attempt in range(max_polls):
                status = self.client.knowledgebase_document_status(full_key)
                state = _document_state(status)
                # Live states seen 12 Dec 2026: awaiting_upload (bytes in
                # S3, watcher not yet registered it) precedes indexing.
                if state and state.lower() not in (
                        "pending", "processing", "indexing", "queued",
                        "uploading", "awaiting_upload"):
                    break
                if attempt + 1 < max_polls:
                    time.sleep(poll_seconds)
        record["document_status"] = _sanitised(status)
        record["document_state"] = _document_state(status)
        self.evidence["knowledge_base"] = record
        return record

    def prove_runbook_searchable(self, query: str, expect_substring: str) -> dict[str, Any]:
        result = self.client.knowledgebase_search(query, limit=3)
        rows = result.get("results", []) if isinstance(result, dict) else []
        hits = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            text = row.get("chunk_text", "")
            hits.append({
                "rerank_score": row.get("rerank_score") or row.get("score"),
                "contains_expected": expect_substring.lower() in text.lower(),
                "chunk_preview": text[:200],
            })
        proof = {"query": query, "expected_substring": expect_substring,
                 "hits": hits,
                 "found": any(h["contains_expected"] for h in hits)}
        self.evidence["verification"]["runbook_search"] = proof
        return proof

    # -- datapack-level verification -------------------------------------------
    def verify_conversation(self, conversation_id: str) -> dict[str, Any]:
        """Read one stored conversation back (messages included)."""
        resp = self.client.conversation_get(conversation_id, include_messages=True)
        messages = _extract_messages(resp)
        proof = {"conversation_id": conversation_id,
                 "message_count": len(messages),
                 "message_previews": [m[:160] for m in messages[:3]]}
        self.evidence["verification"]["conversation_get"] = proof
        return proof

    def datapack_counts(self) -> dict[str, Any]:
        resp = self.client.datapack_describe(include_status=True)
        counts = {}
        if isinstance(resp, dict):
            for key in ("memory_count", "collective_memory_count",
                        "learnings_count", "knowledge_base_file_count",
                        "knowledge_chunk_count"):
                if key in resp:
                    counts[key] = resp[key]
            status = resp.get("status")
            if isinstance(status, dict):
                for key in counts.copy():
                    counts.setdefault(key, status.get(key))
        self.evidence["verification"]["datapack_counts"] = counts
        return counts

    def selflearning(self) -> dict[str, Any]:
        resp = self.client.selflearning_status()
        summary = _sanitised(resp)
        if isinstance(summary, dict):
            # Keep the evidence file small: quality + to-do ids, not examples.
            summary = {k: summary.get(k) for k in
                       ("quality", "open_fixes", "window", "searches")
                       if k in summary} or summary
        self.evidence["verification"]["selflearning_status"] = summary
        return summary

    def finalise(self) -> dict[str, Any]:
        self.evidence["tool_call_counts"] = dict(
            getattr(self.client, "call_counts", {}))
        return self.evidence


def _document_state(status: Any) -> Optional[str]:
    if isinstance(status, dict):
        for key in ("state", "status", "indexing_status", "phase"):
            if isinstance(status.get(key), str):
                return status[key]
        for value in status.values():
            found = _document_state(value)
            if found:
                return found
    return None


def _extract_messages(resp: Any) -> list[str]:
    texts: list[str] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            for key in ("input", "output", "content", "text"):
                if isinstance(obj.get(key), str) and obj[key]:
                    texts.append(obj[key])
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    walk(resp)
    return texts


def _extract_artifact_bytes(resp: Any) -> Optional[bytes]:
    import base64

    if isinstance(resp, dict):
        for key in ("content_base64", "content", "data", "body"):
            value = resp.get(key)
            if isinstance(value, str) and value:
                try:
                    return base64.b64decode(value, validate=True)
                except Exception:
                    return value.encode("utf-8")
        for value in resp.values():
            found = _extract_artifact_bytes(value)
            if found is not None:
                return found
    return None


def evidence_json(evidence: dict[str, Any]) -> str:
    return json.dumps(evidence, indent=2, default=str) + "\n"
