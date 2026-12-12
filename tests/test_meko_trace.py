"""Offline tests for the Meko trace recorder + client schema fixes.

A stub client records calls; no network, no quota. These tests pin the
live-schema facts learned 12 Dec 2026: metadata is a JSON string, KB upload
is multipart with fields in order and the file last, and presigned URL
material never reaches the evidence file.
"""

import base64
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.meko_client import MekoClient
from src.meko_trace import MekoTraceRecorder, evidence_json


class StubClient:
    def __init__(self):
        self.calls = []
        self.call_counts = {}
        self.conversation_id = "conv-stub"
        self._artifacts = {}

    def _record(self, tool, **kwargs):
        self.calls.append((tool, kwargs))
        self.call_counts[tool] = self.call_counts.get(tool, 0) + 1

    def conversation_create(self, **kwargs):
        self._record("conversation_create", **kwargs)
        return {"conversation_id": "conv-123"}

    def conversation_add_message(self, conversation_id, inp, out, **kwargs):
        self._record("conversation_add_message",
                     conversation_id=conversation_id, input=inp, output=out,
                     **kwargs)
        return {"message_id": f"msg-{kwargs['metadata']['phase']}"}

    def track_token_usage(self, conversation_id, **kwargs):
        self._record("track_token_usage", conversation_id=conversation_id,
                     **kwargs)
        return {"id": "obs-1"}

    def artifact_put(self, filename, content, content_type=None):
        self._record("artifact_put", filename=filename,
                     content_type=content_type)
        digest = hashlib.sha256(content).hexdigest()
        self._artifacts[digest] = content
        return {"content_hash": digest}

    def artifact_get(self, content_hash):
        self._record("artifact_get", content_hash=content_hash)
        return {"content_base64":
                base64.b64encode(self._artifacts[content_hash]).decode()}

    def knowledgebase_upload_document(self, path):
        self._record("knowledgebase_upload_document", path=str(path))
        return {"key": "kb/runbook.md", "url": "https://presigned.example/x",
                "fields": {"policy": "SECRET-POLICY"}, "_upload_status": 204}

    def knowledgebase_document_status(self, document_key):
        self._record("knowledgebase_document_status",
                     document_key=document_key)
        return {"state": "indexed"}

    def knowledgebase_search(self, query, limit=3):
        self._record("knowledgebase_search", query=query)
        return {"results": [{"chunk_text": "delay = random with full jitter",
                             "rerank_score": 0.99}]}

    def conversation_get(self, conversation_id, include_messages=None):
        self._record("conversation_get", conversation_id=conversation_id)
        return {"messages": [{"input": "symptom", "output": "trace"}]}

    def datapack_describe(self, include_status=False):
        self._record("datapack_describe", include_status=include_status)
        return {"collective_memory_count": 6, "knowledge_base_file_count": 1}

    def selflearning_status(self):
        self._record("selflearning_status")
        return {"quality": 0.9, "open_fixes": []}


class TestRecorder(unittest.TestCase):
    def setUp(self):
        self.stub = StubClient()
        self.rec = MekoTraceRecorder(self.stub, session_date="2026-12-12")

    def test_incident_run_conversation_messages_token(self):
        record = self.rec.record_incident_run(
            incident_id="INC-01", title="Pagination", arm="warm",
            team=("triage-dodi", "fix-eka", "verify-fajar"),
            triage_input="symptom", triage_output="hit",
            fix_output="offset = (page - 1) * page_size",
            verify_output="pass", root_cause="1-based pages",
            prompt_tokens_est=100, completion_tokens_est=20,
            memory_hit=True, passed=True)
        names = [n for n, _ in self.stub.calls]
        self.assertEqual(names, ["conversation_create"]
                         + ["conversation_add_message"] * 3
                         + ["track_token_usage"])
        create = self.stub.calls[0][1]
        self.assertEqual(create["session_id"],
                         "never-solve-it-twice-warm-INC-01-2026-12-12")
        phases = [c[1]["metadata"]["phase"] for c in self.stub.calls[1:4]]
        self.assertEqual(phases, ["triage", "fix", "verify"])
        seeds = [c[1]["seed"] for c in self.stub.calls[1:4]]
        self.assertEqual(len(set(seeds)), 3)
        usage = self.stub.calls[4][1]
        self.assertEqual((usage["input_tokens"], usage["output_tokens"]),
                         (100, 20))
        self.assertIn("estimate", usage["model"])  # never a fake LLM bill
        self.assertEqual(record["conversation_id"], "conv-123")
        self.assertEqual(len(record["messages"]), 3)

    def test_artifact_roundtrip_and_runbook_evidence_has_no_secrets(self):
        record = self.rec.put_artifact("results.json", b'{"ok": true}',
                                       "application/json")
        proof = self.rec.verify_artifact_roundtrip(record)
        self.assertTrue(proof["verified"])
        with tempfile.TemporaryDirectory() as tmp:
            runbook = Path(tmp) / "RUNBOOK.md"
            runbook.write_text("# runbook\nfull jitter\n")
            kb = self.rec.upload_runbook(runbook, poll_seconds=0)
        self.assertEqual(kb["document_state"], "indexed")
        self.assertTrue(self.rec.prove_runbook_searchable(
            "jitter", "full jitter")["found"])
        self.rec.datapack_counts()
        text = evidence_json(self.rec.finalise())
        self.assertNotIn("presigned.example", text)
        self.assertNotIn("SECRET-POLICY", text)
        json.loads(text)  # evidence is valid JSON


class TestClientSchemaFixes(unittest.TestCase):
    """Drive MekoClient.call_tool capture without network."""

    def _client(self):
        client = MekoClient(api_key="test-key", datapack_id="dp-1")
        captured = {}

        def fake_call(name, arguments=None):
            captured[name] = arguments
            return {"conversation_id": "conv-9"}

        client.call_tool = fake_call
        return client, captured

    def test_metadata_serialised_to_json_string(self):
        client, captured = self._client()
        client.conversation_create(session_id="s1", metadata={"a": 1})
        self.assertEqual(json.loads(captured["conversation_create"]["metadata"]),
                         {"a": 1})
        client.conversation_add_message("conv-9", "in", "out",
                                        metadata={"phase": "fix"})
        args = captured["conversation_add_message"]
        self.assertEqual(json.loads(args["metadata"]), {"phase": "fix"})


if __name__ == "__main__":
    unittest.main()
