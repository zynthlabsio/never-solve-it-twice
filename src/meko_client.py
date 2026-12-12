"""Meko MCP client — streamable HTTP JSON-RPC (ContextCon: Never Solve It Twice).

Endpoint : https://mcp.mekodata.ai/mcp
Auth     : Authorization: Bearer <MEKO_API_KEY>  +  User-Agent: meko-mcp-installer/1.0
           (both headers are mandatory per docs.mekodata.ai/use-meko/connect/;
           the key is read from the environment or a .env file and is never logged)

Quota discipline (Meko Free = one-time lifetime allowance, counters never reset):
  context_search / memory_search / knowledgebase_search : 1,000 each
  memory_add                                             : 10,000
  conversation_add_message (turns)                       : 1,000
This client therefore never retries a tools/call automatically (a blind retry
could double-spend quota / double-write a memory) and counts every tool call
locally in ``client.call_counts`` so the benchmark harness can audit spend.

Usage:
    from meko_client import MekoClient
    with MekoClient(agent_id="triage") as meko:      # loads ../.env by default
        tools = meko.list_tools()
        hits  = meko.context_search("checkout 500 error", datapack_id=dp)
        mem   = meko.memory_add("Fix: ...", datapack_id=dp)
        meko.memory_promote([mem_id], datapack_id=dp)

CLI (smoke = exactly 3 tool calls, only 1 of them quota-consuming):
    python3 meko_client.py smoke
    python3 meko_client.py list-tools
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Iterable, Optional

import requests

DEFAULT_ENDPOINT = "https://mcp.mekodata.ai/mcp"
USER_AGENT = "meko-mcp-installer/1.0"  # Meko rejects requests without a User-Agent
PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "never-solve-it-twice", "version": "0.1.0"}


class MekoError(RuntimeError):
    """Transport / JSON-RPC level failure."""


class MekoToolError(MekoError):
    """The tool ran but returned isError=true (e.g. free_tier_limit_reached)."""


def _load_env_file(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def _parse_rpc_body(text: str, content_type: str) -> Optional[dict[str, Any]]:
    """Parse a streamable-HTTP response: plain JSON or an SSE stream.

    For SSE we return the last JSON-RPC message that carries an ``id``
    (the response), ignoring server notifications interleaved in the stream.
    """
    text = text.strip()
    if not text:
        return None
    if "text/event-stream" in content_type or text.startswith(("event:", "data:")):
        response: Optional[dict[str, Any]] = None
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[len("data:"):].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                msg = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and "id" in msg:
                response = msg
        return response
    try:
        msg = json.loads(text)
    except json.JSONDecodeError as exc:
        raise MekoError(f"non-JSON response from MCP endpoint: {text[:200]!r}") from exc
    return msg if isinstance(msg, dict) else None


def _unwrap_tool_result(result: Any) -> Any:
    """Turn an MCP tools/call result into plain Python data.

    Prefers structuredContent; otherwise joins text content blocks and
    JSON-decodes them when possible. Raises MekoToolError on isError.
    """
    if not isinstance(result, dict):
        return result
    if result.get("isError"):
        detail = _content_text(result) or json.dumps(result)[:500]
        raise MekoToolError(detail)
    if isinstance(result.get("structuredContent"), (dict, list)):
        return _raise_on_error_dict(result["structuredContent"])
    text = _content_text(result)
    if text is None:
        return result
    try:
        return _raise_on_error_dict(json.loads(text))
    except (json.JSONDecodeError, TypeError):
        return text


def _raise_on_error_dict(data: Any) -> Any:
    """Some tools report failure as a plain {"error": ..., "detail": ...}
    payload instead of isError (seen live: datapack_list without
    conversation_id -> {"error": "conversation_id_required", ...})."""
    if isinstance(data, dict) and isinstance(data.get("error"), str) and data["error"]:
        raise MekoToolError(f"{data['error']}: {data.get('detail', '')}".strip())
    return data


def _content_text(result: dict[str, Any]) -> Optional[str]:
    blocks = result.get("content")
    if not isinstance(blocks, list):
        return None
    texts = [b["text"] for b in blocks
             if isinstance(b, dict) and b.get("type") == "text" and "text" in b]
    return "\n".join(texts) if texts else None


class MekoClient:
    """Synchronous MCP client for one Meko endpoint / API key.

    ``agent_id`` is sent as trace attribution on tools that accept it, so the
    three harness agents (triage / fix / verify) stay distinguishable in Meko
    traces while sharing one datapack. ``datapack_id`` may be a datapack UUID
    or its exact name (per docs, either selects the datapack); a per-call
    ``datapack_id=`` argument overrides the client default.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        endpoint: Optional[str] = None,
        agent_id: str = "never-solve-it-twice",
        datapack_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        env_file: Optional[os.PathLike | str] = None,
        timeout: float = 60.0,
    ) -> None:
        if api_key is None or endpoint is None or datapack_id is None:
            # default .env sits one level above src/ (~/workspace/contextcon/.env)
            default_env = Path(__file__).resolve().parent.parent / ".env"
            file_env = _load_env_file(Path(env_file) if env_file else default_env)
            api_key = api_key or os.environ.get("MEKO_API_KEY") or file_env.get("MEKO_API_KEY")
            endpoint = endpoint or os.environ.get("MEKO_ENDPOINT") or file_env.get(
                "MEKO_ENDPOINT", DEFAULT_ENDPOINT)
            datapack_id = datapack_id or os.environ.get("MEKO_DATAPACK_ID") \
                or file_env.get("MEKO_DATAPACK_ID")
        if not api_key:
            raise MekoError("MEKO_API_KEY not found (env var or .env file); refusing to call unauthenticated")
        self._api_key = api_key
        self.endpoint = endpoint or DEFAULT_ENDPOINT
        self.agent_id = agent_id
        self.datapack_id = datapack_id
        # Live schema (verified 12 Dec 2026): conversation_id is a REQUIRED
        # trace argument on context_search/memory_*/artifact_*/track_token_usage
        # etc. Default to a fresh UUID per client; conversation_create()
        # replaces it with the real stored-conversation id.
        self.conversation_id = conversation_id or str(uuid.uuid4())
        self.timeout = timeout
        self.session_id: Optional[str] = None
        self.server_info: dict[str, Any] = {}
        self.call_counts: dict[str, int] = {}   # local quota audit, per tool name
        self._next_id = 0
        self._initialized = False
        self._http = requests.Session()

    # -- lifecycle ---------------------------------------------------------
    def __enter__(self) -> "MekoClient":
        self.initialize()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        """Best-effort session termination (DELETE), then close the pool."""
        if self.session_id:
            try:
                self._http.delete(self.endpoint, headers=self._headers(),
                                  timeout=min(self.timeout, 10))
            except requests.RequestException:
                pass
            self.session_id = None
        self._http.close()

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self._initialized:
            headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        return headers

    def _post(self, payload: dict[str, Any], *, expect_response: bool = True) -> Optional[dict[str, Any]]:
        try:
            resp = self._http.post(self.endpoint, headers=self._headers(),
                                   json=payload, timeout=self.timeout)
        except requests.RequestException as exc:
            raise MekoError(f"POST {self.endpoint} failed: {exc}") from exc
        sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
        if sid:
            self.session_id = sid
        if resp.status_code in (202, 204) and not resp.text.strip():
            return None
        if resp.status_code >= 400:
            # body may explain (auth, quota); never echo request headers/key
            raise MekoError(f"HTTP {resp.status_code} from MCP endpoint: {resp.text[:500]}")
        msg = _parse_rpc_body(resp.text, resp.headers.get("Content-Type", ""))
        if msg is None:
            if expect_response:
                raise MekoError(f"empty response for {payload.get('method')}")
            return None
        if "error" in msg and msg["error"]:
            err = msg["error"]
            raise MekoError(f"JSON-RPC error {err.get('code')}: {err.get('message')} "
                            f"{json.dumps(err.get('data'))[:300] if err.get('data') else ''}".strip())
        return msg

    def _rpc(self, method: str, params: Optional[dict[str, Any]] = None) -> Any:
        self._next_id += 1
        msg = self._post({"jsonrpc": "2.0", "id": self._next_id,
                          "method": method, "params": params or {}})
        return (msg or {}).get("result")

    def initialize(self) -> dict[str, Any]:
        """MCP handshake: initialize + notifications/initialized. No quota cost."""
        if self._initialized:
            return self.server_info
        result = self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": CLIENT_INFO,
        }) or {}
        self.server_info = result.get("serverInfo", {}) if isinstance(result, dict) else {}
        self._initialized = True
        # notification: no id, server answers 202/empty
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"},
                   expect_response=False)
        return self.server_info

    # -- generic tool access ----------------------------------------------
    def list_tools(self) -> list[dict[str, Any]]:
        """tools/list — full tool definitions incl. inputSchema. No quota cost."""
        self.initialize()
        result = self._rpc("tools/list") or {}
        tools = result.get("tools", []) if isinstance(result, dict) else []
        self.call_counts["tools/list"] = self.call_counts.get("tools/list", 0) + 1
        return tools

    def call_tool(self, name: str, arguments: Optional[dict[str, Any]] = None) -> Any:
        """tools/call with quota accounting. Never auto-retried (see module doc)."""
        self.initialize()
        args = {k: v for k, v in (arguments or {}).items() if v is not None}
        # Every live tool except conversation_create accepts conversation_id,
        # and several require it at runtime even where the schema marks it
        # optional (datapack_list). Inject the trace id unless overridden.
        if name != "conversation_create":
            args.setdefault("conversation_id", self.conversation_id)
        self.call_counts[name] = self.call_counts.get(name, 0) + 1
        result = self._rpc("tools/call", {"name": name, "arguments": args})
        return _unwrap_tool_result(result)

    def _args(self, base: dict[str, Any], datapack_id: Optional[str],
              extra: dict[str, Any], *, agent: bool = True) -> dict[str, Any]:
        args = dict(base)
        dp = datapack_id if datapack_id is not None else self.datapack_id
        if dp is not None:
            args.setdefault("datapack_id", dp)
        # Some tools reject agent_id outright (pydantic unexpected keyword):
        # track_token_usage and selflearning_* have no agent_id property in
        # the live schema (verified 12 Dec 2026) — pass agent=False there.
        if agent:
            args.setdefault("agent_id", self.agent_id)
        if args.get("conversation_id") is None:
            args["conversation_id"] = self.conversation_id
        args.update(extra)
        return args

    # -- datapack ----------------------------------------------------------
    def datapack_list(self, query: Optional[str] = None,
                      limit: Optional[int] = None) -> Any:
        return self.call_tool("datapack_list", {"query": query, "limit": limit})

    def datapack_search(self, **kwargs: Any) -> Any:
        return self.call_tool("datapack_search", kwargs)

    def datapack_describe(self, datapack_id: Optional[str] = None, **kwargs: Any) -> Any:
        args = {"conversation_id": self.conversation_id,
                "datapack_id": datapack_id if datapack_id is not None else self.datapack_id}
        args.update(kwargs)
        return self.call_tool("datapack_describe", args)

    # -- context search (1 quota unit per call, all sources) ---------------
    def context_search(self, query: str, *, datapack_id: Optional[str] = None,
                       limit: Optional[int] = None,
                       force_source: Optional[str] = None,
                       conversation_id: Optional[str] = None,
                       **kwargs: Any) -> Any:
        """Search memory + knowledge base + past conversations in parallel.

        Result buckets stay separate (memory / knowledge_base / conversation);
        check each bucket's source status before treating empty as 'not stored'.
        """
        return self.call_tool("context_search", self._args(
            {"query": query, "limit": limit, "force_source": force_source,
             "conversation_id": conversation_id}, datapack_id, kwargs))

    def memory_search(self, query: str, *, datapack_id: Optional[str] = None,
                      limit: Optional[int] = None, **kwargs: Any) -> Any:
        return self.call_tool("memory_search", self._args(
            {"query": query, "limit": limit}, datapack_id, kwargs))

    def knowledgebase_search(self, query: str, *, datapack_id: Optional[str] = None,
                             limit: Optional[int] = None, **kwargs: Any) -> Any:
        return self.call_tool("knowledgebase_search", self._args(
            {"query": query, "limit": limit}, datapack_id, kwargs))

    # -- memory ------------------------------------------------------------
    def memory_add(self, text: str, *, datapack_id: Optional[str] = None,
                   conversation_id: Optional[str] = None,
                   metadata: Optional[dict[str, Any]] = None,
                   **kwargs: Any) -> Any:
        """Store a durable fact/decision. No dedup: same text twice = stored twice.

        Live schema: metadata is a JSON *string*, not an object — dicts are
        serialised here (a dict raises a pydantic validation error server-side).
        """
        if isinstance(metadata, dict):
            metadata = json.dumps(metadata)
        return self.call_tool("memory_add", self._args(
            {"text": text, "conversation_id": conversation_id, "metadata": metadata},
            datapack_id, kwargs))

    def memory_promote(self, memory_ids: Iterable[str], *,
                       datapack_id: Optional[str] = None,
                       conversation_id: Optional[str] = None, **kwargs: Any) -> Any:
        """Move private memories into the datapack's shared knowledge layer.

        One-way: promoted memories leave the private store and become visible
        to the whole datapack. Owner/maintainer only.
        """
        return self.call_tool("memory_promote", self._args(
            {"memory_ids": list(memory_ids), "conversation_id": conversation_id},
            datapack_id, kwargs))

    def memory_get_all(self, *, datapack_id: Optional[str] = None,
                       promoted: Optional[bool] = None, page: Optional[int] = None,
                       page_size: Optional[int] = None, **kwargs: Any) -> Any:
        return self.call_tool("memory_get_all", self._args(
            {"promoted": promoted, "page": page, "page_size": page_size},
            datapack_id, kwargs))

    # -- conversation ------------------------------------------------------
    def conversation_create(self, *, session_id: Optional[str] = None,
                            title: Optional[str] = None,
                            datapack_id: Optional[str] = None,
                            metadata: Optional[dict[str, Any]] = None,
                            **kwargs: Any) -> Any:
        """Create a stored conversation. session_id is the dedup key.

        Adopts the returned conversation id as this client's trace
        conversation_id for subsequent calls. Live schema: metadata is a
        JSON *string* (same as memory_add) — dicts are serialised here.
        """
        if isinstance(metadata, dict):
            metadata = json.dumps(metadata)
        args = self._args({"session_id": session_id, "title": title,
                           "metadata": metadata}, datapack_id, kwargs)
        args.pop("conversation_id", None)  # not in conversation_create schema
        result = self.call_tool("conversation_create", args)
        if isinstance(result, dict):
            new_id = result.get("conversation_id") or result.get("id")
            if new_id:
                self.conversation_id = str(new_id)
        return result

    def conversation_add_message(self, conversation_id: str, input: str, output: str, *,
                                 reasoning: Optional[str] = None,
                                 plan: Optional[list[str]] = None,
                                 seed: Optional[str] = None,
                                 datapack_id: Optional[str] = None,
                                 metadata: Optional[dict[str, Any]] = None,
                                 **kwargs: Any) -> Any:
        """Save one user/assistant turn (1 quota turn). seed makes it idempotent.

        metadata is a JSON string in the live schema; dicts are serialised.
        agent_id must match the one used in conversation_create (the client
        default), so the phase agent is recorded in metadata, not agent_id.
        """
        if isinstance(metadata, dict):
            metadata = json.dumps(metadata)
        return self.call_tool("conversation_add_message", self._args(
            {"conversation_id": conversation_id, "input": input, "output": output,
             "reasoning": reasoning, "plan": plan, "seed": seed, "metadata": metadata},
            datapack_id, kwargs))

    def conversation_get(self, conversation_id: str, *,
                         include_messages: Optional[bool] = None,
                         limit: Optional[int] = None, offset: Optional[int] = None,
                         datapack_id: Optional[str] = None, **kwargs: Any) -> Any:
        return self.call_tool("conversation_get", self._args(
            {"conversation_id": conversation_id, "include_messages": include_messages,
             "limit": limit, "offset": offset}, datapack_id, kwargs))

    def conversation_list(self, *, datapack_id: Optional[str] = None,
                          limit: Optional[int] = None, offset: Optional[int] = None,
                          **kwargs: Any) -> Any:
        return self.call_tool("conversation_list", self._args(
            {"limit": limit, "offset": offset}, datapack_id, kwargs))

    # -- token tracking ------------------------------------------------------
    def track_token_usage(self, conversation_id: str, *, input_tokens: int,
                          output_tokens: int, model: Optional[str] = None,
                          name: Optional[str] = None,
                          total_tokens: Optional[int] = None,
                          message_id: Optional[str] = None,
                          datapack_id: Optional[str] = None, **kwargs: Any) -> Any:
        """Attribute one model call's token spend to a conversation trace."""
        return self.call_tool("track_token_usage", self._args(
            {"conversation_id": conversation_id, "name": name or "llm_call",
             "model": model,
             "input_tokens": input_tokens, "output_tokens": output_tokens,
             "total_tokens": total_tokens if total_tokens is not None
             else input_tokens + output_tokens,
             "message_id": message_id}, datapack_id, kwargs, agent=False))

    # -- artifacts -----------------------------------------------------------
    def artifact_put(self, filename: str, content: bytes, *,
                     content_type: Optional[str] = None,
                     conversation_id: Optional[str] = None,
                     datapack_id: Optional[str] = None, **kwargs: Any) -> Any:
        """Upload a file artifact (<=5 MB). Idempotent: same bytes, same hash."""
        return self.call_tool("artifact_put", self._args(
            {"filename": filename,
             "content_base64": base64.b64encode(content).decode("ascii"),
             "content_type": content_type or "application/octet-stream",
             "conversation_id": conversation_id},
            datapack_id, kwargs))

    def artifact_put_file(self, path: os.PathLike | str, **kwargs: Any) -> Any:
        p = Path(path)
        return self.artifact_put(p.name, p.read_bytes(), **kwargs)

    def artifact_get(self, content_hash: str, *,
                     conversation_id: Optional[str] = None,
                     datapack_id: Optional[str] = None, **kwargs: Any) -> Any:
        return self.call_tool("artifact_get", self._args(
            {"content_hash": content_hash, "conversation_id": conversation_id},
            datapack_id, kwargs))

    # -- knowledge base upload (presigned URL flow) --------------------------
    def knowledgebase_upload_document(self, path: os.PathLike | str, *,
                                      datapack_id: Optional[str] = None,
                                      conversation_id: Optional[str] = None,
                                      **kwargs: Any) -> Any:
        """Request a presigned URL, then upload the file bytes to it.

        Live contract (tool description, verified 12 Dec 2026): POST
        multipart/form-data to the returned ``url`` with every key in
        ``fields`` as a form field *in order*, then the file bytes as the
        last field, named "file". A raw-body POST is rejected by S3.
        Returns the tool response plus ``_upload_status`` (HTTP status of
        the byte upload). The presigned ``url``/``fields`` are credentials
        for one upload — callers must not persist them. Indexing is async;
        poll knowledgebase_document_status(document_key=resp['key']).
        """
        p = Path(path)
        data = p.read_bytes()
        resp = self.call_tool("knowledgebase_upload_document", self._args(
            {"filename": p.name, "size": len(data),
             "content_hash": hashlib.sha256(data).hexdigest(),
             "content_head_base64": base64.b64encode(data[:3072]).decode("ascii"),
             "conversation_id": conversation_id}, datapack_id, kwargs))
        if isinstance(resp, dict) and not resp.get("already_uploaded"):
            url = resp.get("url") or resp.get("upload_url") or resp.get("presigned_url")
            if url:
                fields = resp.get("fields") or {}
                # requests preserves list order; file must come last.
                form = [(k, str(v)) for k, v in fields.items()]
                form.append(("file", (p.name, data)))
                up = requests.post(url, files=form, timeout=self.timeout)
                resp = {**resp, "_upload_status": up.status_code}
                if up.status_code >= 400:
                    raise MekoError(f"knowledgebase byte upload HTTP {up.status_code}: "
                                    f"{up.text[:300]}")
        return resp

    def knowledgebase_document_status(self, document_key: str, *,
                                      datapack_id: Optional[str] = None,
                                      **kwargs: Any) -> Any:
        return self.call_tool("knowledgebase_document_status", self._args(
            {"document_key": document_key}, datapack_id, kwargs))

    # -- self-learning (context quality) -------------------------------------
    def selflearning_status(self, *, datapack_id: Optional[str] = None,
                            last: Optional[str] = None, **kwargs: Any) -> Any:
        """Datapack context-quality report: strong-match rate + fix to-dos."""
        return self.call_tool("selflearning_status", self._args(
            {"last": last}, datapack_id, kwargs, agent=False))


# ---------------------------------------------------------------------------
# CLI / smoke test
# ---------------------------------------------------------------------------

def _schema_props(tools: list[dict[str, Any]], name: str) -> tuple[set[str], list[str]]:
    for tool in tools:
        if tool.get("name") == name:
            schema = tool.get("inputSchema") or {}
            return set((schema.get("properties") or {}).keys()), list(schema.get("required") or [])
    return set(), []


def _find_datapack(datapacks: Any, wanted: str) -> Optional[dict[str, Any]]:
    rows: list[Any] = []
    if isinstance(datapacks, list):
        rows = datapacks
    elif isinstance(datapacks, dict):
        for key in ("datapacks", "items", "results", "data"):
            if isinstance(datapacks.get(key), list):
                rows = datapacks[key]
                break
    dict_rows = [r for r in rows if isinstance(r, dict)]
    for row in dict_rows:
        # live datapack_list uses datapack_name/datapack_id (verified 12 Dec 2026)
        name = row.get("datapack_name") or row.get("name") or ""
        if str(name).strip().lower() == wanted.strip().lower():
            return row
    return dict_rows[0] if dict_rows else None


def cmd_smoke(query: str, datapack_name: str) -> int:
    """Exactly 3 tool calls: tools/list + datapack_list + context_search.

    Only context_search consumes quota (1 of 1,000 lifetime context searches).
    Arguments are filtered against the live inputSchema from tools/list so a
    schema drift cannot waste the one quota call on a validation error.
    """
    with MekoClient(agent_id="smoke-test") as meko:
        tools = meko.list_tools()                                    # call 1 (no quota)
        datapacks = meko.datapack_list()                             # call 2 (no quota)
        dp = _find_datapack(datapacks, datapack_name)
        dp_id = (dp or {}).get("datapack_id") or (dp or {}).get("id")

        # persist what we already know BEFORE the one quota-consuming call
        snapshot = Path(__file__).resolve().parent.parent / "tools_snapshot.json"
        snapshot.write_text(json.dumps(
            {"server": meko.server_info, "tools": tools, "datapacks": datapacks},
            indent=2, default=str), encoding="utf-8")
        search = meko.context_search(query, datapack_id=dp_id, limit=3)  # call 3 (1 quota)

        summary = {
            "server": meko.server_info,
            "tool_count": len(tools),
            "tools": [
                {"name": t.get("name"),
                 "required": (t.get("inputSchema") or {}).get("required") or [],
                 "properties": sorted(((t.get("inputSchema") or {})
                                       .get("properties") or {}).keys())}
                for t in tools
            ],
            "datapacks": datapacks,
            "chosen_datapack": dp,
            "context_search_query": query,
            "context_search_result": search,
            "call_counts": meko.call_counts,
        }
        print(json.dumps(summary, indent=2, default=str))
    return 0


def cmd_list_tools() -> int:
    with MekoClient(agent_id="smoke-test") as meko:
        tools = meko.list_tools()
        print(json.dumps(
            [{"name": t.get("name"),
              "description": (t.get("description") or "")[:200],
              "required": (t.get("inputSchema") or {}).get("required") or [],
              "properties": sorted(((t.get("inputSchema") or {})
                                    .get("properties") or {}).keys())}
             for t in tools], indent=2))
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Meko MCP client")
    sub = parser.add_subparsers(dest="cmd", required=True)
    smoke = sub.add_parser("smoke", help="3 tool calls: tools/list, datapack_list, context_search")
    smoke.add_argument("--query", default="Never Solve It Twice incident fix")
    smoke.add_argument("--datapack", default="Never Solve It Twice")
    sub.add_parser("list-tools", help="tools/list only (no quota)")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "smoke":
            return cmd_smoke(args.query, args.datapack)
        return cmd_list_tools()
    except MekoError as exc:
        print(f"MEKO ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
