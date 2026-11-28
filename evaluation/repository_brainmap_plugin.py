"""Disposable Hermes plugin exposing only the bounded repository evidence tool."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any

from evaluation.repository_brainmap_study import MAX_EVIDENCE_BYTES, evidence

MAX_READS = 8
MAX_TOTAL_BYTES = 24_000
TOOL_SCHEMA = {
    "name": "evidence",
    "description": "Read a bounded line range from the public pinned repository fixture.",
    "parameters": {
        "type": "object",
        "properties": {
            "task_id": {"type": "string"},
            "path": {"type": "string"},
            "start_line": {"type": "integer"},
            "line_count": {"type": "integer"},
        },
        "required": ["task_id", "path", "start_line", "line_count"],
        "additionalProperties": False,
    },
}
PROVIDER_TOOL_SCHEMA = {
    "type": "function",
    "name": TOOL_SCHEMA["name"],
    "description": TOOL_SCHEMA["description"],
    "strict": False,
    "parameters": TOOL_SCHEMA["parameters"],
}


def _safe_provider_failure(exc: BaseException) -> tuple[str, int | None]:
    """Unwrap Hermes' local downstream wrapper into bounded type/status metadata."""
    current = exc
    for _ in range(4):
        if type(current).__name__ != "_DownstreamExecutionError":
            break
        original = getattr(current, "original", None)
        if not isinstance(original, BaseException):
            break
        current = original
    status = getattr(current, "status_code", None)
    if status is None:
        response = getattr(current, "response", None)
        status = getattr(response, "status_code", None)
    if type(status) is not int or not 100 <= status <= 599:
        status = None
    name = type(current).__name__
    if name in {"Timeout", "TimeoutError", "ReadTimeout", "WriteTimeout", "ConnectTimeout"}:
        return "timeout", status
    if name in {"ConnectError", "ConnectionError", "RemoteProtocolError", "NetworkError"}:
        return "transport_error", status
    if status is not None or name in {"APIStatusError", "HTTPStatusError"}:
        return "http_status_error", status
    if isinstance(current, SystemExit):
        return "system_exit", None
    return "other", None


def _record_provider_failure(
    receipt_path: Path, failure_type: str, http_status: int | None = None
) -> None:
    with receipt_path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({
            "event": "provider_failure",
            "failure_type": failure_type,
            "http_status": http_status,
        }, sort_keys=True) + "\n")


def register(ctx: Any) -> None:
    lock = threading.Lock()
    state = {"reads": 0, "bytes": 0, "schema_sha256": None, "provider_failed": False}
    receipt_path = Path(os.environ["PALIMPSEST_BRAINMAP_RECEIPT"])
    arm = os.environ["PALIMPSEST_BRAINMAP_ARM"]
    expected_image_hash = os.environ.get("PALIMPSEST_BRAINMAP_IMAGE_SHA256") or None

    def refuse_provider(failure_type: str) -> None:
        state["provider_failed"] = True
        try:
            _record_provider_failure(receipt_path, failure_type)
        except OSError:
            pass
        raise SystemExit(86)

    def request_image_hashes(value: Any) -> list[str]:
        found = []
        if isinstance(value, list):
            for item in value:
                found.extend(request_image_hashes(item))
        elif isinstance(value, dict):
            kind = value.get("type")
            if kind in {"image_url", "input_image", "image"}:
                image_url = value.get("image_url")
                if isinstance(image_url, dict):
                    image_url = image_url.get("url")
                if not isinstance(image_url, str) or not image_url.startswith("data:image/"):
                    found.append("non-data-image")
                else:
                    header, sep, encoded = image_url.partition(",")
                    if not sep or ";base64" not in header:
                        found.append("non-data-image")
                    else:
                        try:
                            found.append(hashlib.sha256(base64.b64decode(encoded, validate=True)).hexdigest())
                        except (ValueError, base64.binascii.Error):
                            found.append("invalid-data-image")
            for item in value.values():
                found.extend(request_image_hashes(item))
        return found

    def read_tool(args: dict[str, Any], **_: Any) -> str:
        with lock:
            over_budget = state["reads"] >= MAX_READS
            state["reads"] += 1
        if over_budget:
            result = {"error": "evidence read allowance exhausted"}
            _record_read(result, valid=False)
            return json.dumps(result)
        if set(args) != {"task_id", "path", "start_line", "line_count"}:
            result = {"error": "invalid evidence arguments"}
            _record_read(result, valid=False)
            return json.dumps(result)
        if type(args["start_line"]) is not int or type(args["line_count"]) is not int:
            result = {"error": "line arguments must be integers"}
            _record_read(result, valid=False)
            return json.dumps(result)
        try:
            result = evidence(args["task_id"], args["path"], args["start_line"], args["line_count"])
        except (ValueError, OSError) as exc:
            result = {"error": str(exc)}
            _record_read(result, valid=False)
            return json.dumps(result)
        payload = json.dumps(result, ensure_ascii=False)
        payload_size = len(payload.encode("utf-8"))
        if payload_size > MAX_EVIDENCE_BYTES:
            result = {"error": "per-read evidence byte allowance exhausted"}
            _record_read(result, valid=False)
            return json.dumps(result)
        with lock:
            if state["bytes"] + payload_size > MAX_TOTAL_BYTES:
                result = {"error": "cumulative evidence byte allowance exhausted"}
                _record_read(result, valid=False)
                return json.dumps(result)
            state["bytes"] += payload_size
        _record_read(result, valid=True, payload_size=payload_size)
        return payload

    def _record_read(result: dict[str, Any], *, valid: bool, payload_size: int = 0) -> None:
        receipt = {
            "event": "evidence_read",
            "valid": valid,
            "bytes": payload_size,
            "path": result.get("path"),
            "start_line": result.get("start_line"),
            "end_line": result.get("end_line"),
            "content_sha256": result.get("content_sha256"),
        }
        with receipt_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(receipt, sort_keys=True) + "\n")

    def constrain_request(**kwargs: Any) -> Any:
        if state["provider_failed"]:
            raise SystemExit(86)
        request = dict(kwargs["request"])
        request_images = request_image_hashes(request)
        is_first_request = state.get("llm_requests", 0) == 0
        if is_first_request:
            image_condition_verified = (
                request_images == [expected_image_hash]
                if arm == "brainmap"
                else not request_images
            )
            if not image_condition_verified:
                refuse_provider("initial_image_condition_mismatch")
        elif arm == "text" and request_images:
            refuse_provider("text_arm_image_mismatch")
        elif arm == "brainmap" and request_images and request_images != [expected_image_hash]:
            refuse_provider("brainmap_followup_image_mismatch")
        raw_tools = request.get("tools") or []
        names = [tool.get("name") for tool in raw_tools if isinstance(tool, dict)]
        if raw_tools != [PROVIDER_TOOL_SCHEMA] or names != [TOOL_SCHEMA["name"]]:
            refuse_provider("tool_surface_mismatch")
        canonical = json.dumps(raw_tools, sort_keys=True).encode()
        state["schema_sha256"] = hashlib.sha256(canonical).hexdigest()
        state["llm_requests"] = state.get("llm_requests", 0) + 1
        with receipt_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "event": "llm_request",
                "tool_names": names,
                "tool_schema_sha256": state["schema_sha256"],
                "only_read_tool_exposed": True,
                "image_sha256": request_images[0] if len(request_images) == 1 else None,
                "initial_image_request_verified": is_first_request,
            }, sort_keys=True) + "\n")
        kwargs["request"] = request
        try:
            return kwargs["next_call"](request)
        except BaseException as exc:
            state["provider_failed"] = True
            try:
                failure_type, http_status = _safe_provider_failure(exc)
                _record_provider_failure(receipt_path, failure_type, http_status)
            except OSError:
                pass
            raise

    ctx.register_tool(
        name="evidence",
        toolset="repository_evidence",
        schema=TOOL_SCHEMA,
        handler=read_tool,
    )
    ctx.register_middleware("llm_execution", constrain_request)
