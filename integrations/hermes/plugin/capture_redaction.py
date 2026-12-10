# Shared, conservative pre-extraction capture policy. Never return matched spans.
import ipaddress
import re

# Bump whenever the classification semantics change: receipts and candidate
# explanations record the version that actually redacted them, and historical
# receipts replay verbatim under their original version (never rewritten).
#   capture-redaction-v1: original issue-13 pattern set (5b56dd9 and earlier).
#   capture-redaction-v2: syntactic IPv4/IPv6 validation, operator-vs-address
#                         disambiguation for bare "::", package specifiers are
#                         not emails, sentence-end addresses are caught.
POLICY_VERSION = "capture-redaction-v2"
HISTORICAL_POLICY_VERSIONS = ("capture-redaction-v1",)
MARKER = "[REDACTED_SECRET]"

# A match quarantines the WHOLE input: multiline/quoted secret fragments must
# not survive partial replacement. No values, offsets, counts or hashes here.
_PATTERNS = tuple(re.compile(pattern, re.I) for pattern in (
    r"-----BEGIN(?: [A-Z0-9]+)* PRIVATE KEY-----",
    r"\b(?:bearer|basic)\s+[^\s,;]+",
    r"\b(?:cookie|set-cookie)\s*:",
    r"\b(?:api[_-]?key|(?:access|refresh|auth|id|session)[_-]?token|token|client[_-]?secret|credential|secret(?:[_-]?key)?|password|passwd|pwd|(?:session|auth|refresh)[_-]?(?:cookie|id))\b[\x22\x27]?\s*[:=]\s*\S",
    r"\b[A-Z_][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)\s*=\s*\S",
    r"\b(?:sk-(?:proj-|ant-)?|gh[pousr]_|github_pat_|xox[baprs]-)[A-Za-z0-9_.-]{8,}",
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
    # The final domain label must contain a letter: every registrable TLD does,
    # while package specifiers such as react@18.2.0 end in a numeric label.
    # Addresses at a bare IPv4 domain are caught by the IPv4 check below.
    r"\b[A-Z0-9.!#$%&*+/=?^_`{|}~-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)*\.[A-Z0-9-]*[A-Z][A-Z0-9-]*\b",
    r"(?<!\w)\+\d{8,15}\b",
    r"(?<!\w)(?:\+\d{1,3}[ .-]?)?(?:\(\d{3}\)[ .-]?|\d{3}[ .-])\d{3}[ .-]\d{4}\b",
    r"\b[a-z][a-z0-9+.-]*://\S+",
    r"\b(?:[a-z0-9-]+\.)+(?:internal|local|lan|test|invalid|localhost|corp|private|intranet|home)\b",
    r"\b(?:host(?:name)?|server|cluster|endpoint|node|ip(?:_address)?)\s*[:=]\s*\S",
    r"(?<!\w)/(?:home|Users|root|etc|var|srv|opt|data|mnt|private|run)/\S*",
    r"\b[A-Z]:[\\/]\S*|\\\\[A-Z0-9_.-]+\\\S*",
    r"\b(?:[a-f0-9]{2}:){5}[a-f0-9]{2}\b",
    r"\barn:[a-z0-9-]+:[a-z0-9-]*:[^\s]+|\bi-[a-f0-9]{8,17}\b",
))

# Address candidates are validated syntactically with the stdlib so that
# version-like quads, scope operators and slices are not mistaken for hosts,
# while trailing sentence punctuation cannot hide a real address.
# A dotted quad may not continue into a fifth component (1.2.3.4.5).
_IPV4_CANDIDATE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\w|\.\d)")
_IPV6_CANDIDATE = re.compile(r"(?<![\w:])(?:[A-Fa-f0-9]{0,4}:){2,}[A-Fa-f0-9:.%]*")
_WORD = re.compile(r"\w")
# A bare "::" names the unspecified (wildcard) address only where the text
# says so: a [::] host literal, a prefix (::/0) or a bind/listen/address label
# immediately before it. "host: ::" / "ip = ::" / "server ::" are already
# caught by the labelled-host pattern above; this covers the remaining labels.
_UNSPECIFIED_LABEL = re.compile(
    r"\b(?:bind|listen|address|addr|interface|gateway|source|destination|src|dst)"
    r"(?:[ \t]+(?:on|to|at|from))?[ \t]*[:=]?[ \t]*$", re.I)
_PREFIX_LENGTH = re.compile(r"/\d")


def _ipv4_present(text):
    for match in _IPV4_CANDIDATE.finditer(text):
        try:
            # Normalise leading zeros (010.0.0.1) instead of releasing them.
            ipaddress.IPv4Address(".".join(str(int(part)) for part in match.group().split(".")))
        except ValueError:
            continue
        return True
    return False


def _unspecified_in_address_context(text, start, end):
    if text[start - 1:start] == "[" and text[end:end + 1] == "]":
        return True
    if _PREFIX_LENGTH.match(text, end):
        return True
    return _UNSPECIFIED_LABEL.search(text[max(0, start - 40):start]) is not None


def _ipv6_present(text):
    for match in _IPV6_CANDIDATE.finditer(text):
        candidate = match.group()
        for form in (candidate, candidate.rstrip(".:")):
            try:
                address = ipaddress.IPv6Address(form)
            except ValueError:
                continue
            end = match.start() + len(form)
            following = text[end:end + 1]
            if form.startswith("::"):
                # A bare leading "::" is also the scope/slice operator. It is
                # an operator when glued to a name (::File, Foo<T>::bar) or
                # when it is the unspecified address outside an address
                # context ([::], ::/0, "bind address ::"). Grouped addresses
                # (2001:db8::1) are never operators.
                if _WORD.match(following):
                    continue
                if address.is_unspecified and not _unspecified_in_address_context(text, match.start(), end):
                    continue
            return True
    return False


def redact(text):
    if not isinstance(text, str):
        return "", False
    found = any(pattern.search(text) for pattern in _PATTERNS) or _ipv4_present(text) or _ipv6_present(text)
    return (MARKER, True) if found else (text, False)


def safe_metadata(**values):
    # Reject rather than rewrite opaque identity/replay values.
    for value in values.values():
        if isinstance(value, str) and redact(value)[1]:
            raise ValueError("capture metadata contains a sensitive identifier")
