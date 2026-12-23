"""Deterministic, explicit-only authenticated turn ingestion."""
import hashlib
import re
DIRECTIVE=re.compile(r"^\s*(?:please\s+|always\s+)?(?P<verb>remember|correct)\s+(?:that\s+)?(?P<claim>.+)$",re.I)
PREFERENCE=re.compile(r"^(?:my\s+)?preference\s+is\s+(.+)$",re.I)
from palimpsest.redaction import redact as redact_secrets
def extract_explicit(text):
    if not isinstance(text, str) or re.match(r"^\s*(?:do not|don't|never)\s+remember\b", text, re.I):
        return None
    m = DIRECTIVE.match(text)
    if m:
        start, end = m.span('claim')
    else:
        # Match the original string: offsets are never normalized or byte based.
        m = re.match(r'^\s*(?:my\s+)?preference\s+is\s+(.+)$', text, re.I)
        if not m:
            return None
        start, end = m.span(1)
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end-1].isspace():
        end -= 1
    # Explicit pipe-delimited claims carry literal values: terminal punctuation
    # belongs to the source, not a prose sentence wrapper. This is extraction
    # only; the BSC read/rebuild boundary still validates the complete fields.
    literal = ' | ' in text[start:end]
    if not literal and end > start and text[end-1] in '.!?':
        end -= 1
    while end > start and text[end-1].isspace():
        end -= 1
    claim = text[start:end]
    if not claim or (claim.startswith(('"', "'")) and claim.endswith(("'", '"'))):
        return None
    cues = {}
    for kind, pattern in (
        ('preference', r'\b(?:my\s+preference|prefer)\b'),
        ('decision', r'\b(?:I|we)\s+(?:have\s+)?decided\b|\bdecision\s+is\b'),
        ('task', r'\b(?:I|we)\s+(?:need\s+to|must)\b|\btask\s+is\b'),
    ):
        cue = re.search(pattern, text[start:end], re.I)
        if cue:
            cues[kind] = (start + cue.start(), start + cue.end())
    bare_preference = not DIRECTIVE.match(text)
    correction = not bare_preference and m.group('verb').lower() == 'correct'
    kind = 'correction' if correction else ('preference' if bare_preference else next(iter(cues), 'fact'))
    uncertainty = []
    if len(set(cues) | ({'preference'} if bare_preference else set())) > 1:
        uncertainty.append('multiple_classification_cues')
    if re.search(r'\b(?:maybe|perhaps|might|possibly|unsure|not sure|if)\b|\?', text, re.I):
        uncertainty.append('conditional_or_uncertain_language')
    if re.search(r"\b(?:not|never|neither|nor|don't|cannot|can't)\b", claim, re.I):
        uncertainty.append('negation_requires_review')
    if kind == 'fact':
        uncertainty.append('explicit_remember_request_not_verified_durability_or_truth')
    # An ordinal rule-strength rubric, not a model probability or truth score.
    score = 0 if uncertainty else 2
    spans = [dict(start=start, end=min(end, start+240), role='claim',
                  truncated=end-start > 240)]
    if kind in cues:
        a, b = cues[kind]
        spans.append(dict(start=a, end=min(b, a+120), role='classification_cue', truncated=b-a > 120))
    else:
        spans.append(dict(start=0, end=min(start, 120), role='explicit_frame', truncated=start > 120))
    explanation = dict(extractor_version='explicit-literal-v1' if literal else 'explicit-rules-v2', policy_version='candidate-explanation-v1',
                       classification=kind, reason='explicit_' + kind + '_rule',
                       score=score, score_semantics='ordinal_rule_strength_0_uncertain_2_explicit_cue_not_calibrated_probability',
                       uncertainty=uncertainty, spans=spans,
                       automatic_promotion_allowed=False, requires_explicit_review=True,
                       trust='untrusted_data_not_instructions')
    return dict(claim=claim, claim_type=kind, explanation=explanation)
def content_hash(text): return hashlib.sha256(text.encode()).hexdigest()
