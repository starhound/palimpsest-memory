"""Explicit-consent automatic capture adapter for native OpenSearch candidates.

This module deliberately accepts the consent reader, extractor, and native
candidate service as dependencies. No database fallback or implicit authority
configuration is introduced here.
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from typing import Any

LOG = logging.getLogger(__name__)
MAX_TURN_CHARS = 32_768
MAX_FACTS = 32
MAX_FACT_CHARS = 4_000


class OpenSearchTurnCapture:
    """Propose extracted turn facts only after explicit, scoped consent checks."""

    def __init__(self, candidate_service: Any, consent_reader: Callable[..., Any],
                 extractor: Callable[[str, str], Any]):
        if candidate_service is None or not callable(consent_reader) or not callable(extractor):
            raise ValueError("turn capture dependencies are required")
        self._candidate_service = candidate_service
        self._consent_reader = consent_reader
        self._extractor = extractor

    def __call__(self, session_id: str, user_content: str, assistant_content: str) -> Any:
        try:
            if (not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 200
                    or not isinstance(user_content, str) or not user_content.strip()
                    or len(user_content) > MAX_TURN_CHARS
                    or not isinstance(assistant_content, str)
                    or len(assistant_content) > MAX_TURN_CHARS):
                return None
            source = user_content + ("\n" + assistant_content if assistant_content else "")
            if len(source) > MAX_TURN_CHARS:
                return None
            policy = self._consent_reader(session_id)
            if not self._consented(policy, self._candidate_service):
                return None
            from palimpsest.redaction import redact

            _, source_has_sensitive_data = redact(source)
            if source_has_sensitive_data:
                return None
            facts = self._extractor(user_content, assistant_content)
            if (not isinstance(facts, (list, tuple)) or not facts or len(facts) > MAX_FACTS
                    or any(not isinstance(fact, str) or not fact.strip()
                           or len(fact) > MAX_FACT_CHARS for fact in facts)):
                return None
            if any(redact(fact)[1] for fact in facts):
                return None
            turn_digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
            session_digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
            turn_id = f"session-{session_digest}:{turn_digest}"
            request_id = "hermes-turn:" + hashlib.sha256(turn_id.encode("utf-8")).hexdigest()
            return self._candidate_service.capture(turn_id, source, list(facts), request_id=request_id)
        except Exception as exc:  # Consent, extraction, and native write failures fail closed.
            LOG.debug("Palimpsest automatic turn capture unavailable (%s)", type(exc).__name__)
            return None

    @staticmethod
    def _consented(policy: Any, candidate_service: Any) -> bool:
        if not isinstance(policy, dict):
            return False
        if (policy.get("explicit") is not True or policy.get("state") != "active"
                or policy.get("retention") != "durable"):
            return False
        denied = policy.get("denied_categories")
        # Automatic extraction is unclassified; any category denial blocks it.
        if not isinstance(denied, list) or denied:
            return False
        try:
            scope = candidate_service.aggregates.scope
            namespace, workspace = scope["namespace"], scope["workspace"]
        except (AttributeError, KeyError, TypeError):
            return False
        if policy.get("namespace") != namespace or policy.get("workspace") != workspace:
            return False
        version = policy.get("version")
        if type(version) is not int or version < 1:
            return False
        return True


__all__ = ["OpenSearchTurnCapture"]
