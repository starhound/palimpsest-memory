"""Explicit temporal expressions, not natural-language date extraction.

Normalization is a read-only proposal; it never changes a memory's validity.
New date ranges require a caller-supplied IANA timezone. Legacy day expressions
retain the documented UTC calendar policy. Confidence is a rule label, not a
probability, provenance score, or authorization to persist an inference.
"""
import re
from datetime import datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .freshness import FreshnessPolicy

VERSION = 'temporal-interval-v1'
DAY = re.compile(r'\d{4}-\d{2}-\d{2}')
STAMP = re.compile(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})')


def instant_value(value):
    """Exact SQLite comparison key using the existing canonical UTC policy.

    Integer microseconds avoid julianday's loss of submillisecond boundaries.
    Legacy date-only/naive stored values retain FreshnessPolicy's UTC policy;
    the new public overlap grammar separately requires explicit offsets.
    """
    try:
        parsed = FreshnessPolicy._timestamp(value)
    except OverflowError:
        return None
    if parsed is None:
        return None
    delta = parsed - datetime(1970, 1, 1, tzinfo=dt_timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds


def iso(value):
    return value.astimezone(dt_timezone.utc).isoformat().replace('+00:00', 'Z') if value is not None else None


def aware_timestamp(value, name):
    """New interval API: offsets required; do not infer a local zone."""
    if not isinstance(value, str) or not STAMP.fullmatch(value):
        raise ValueError(f'{name} requires an ISO timestamp with an explicit UTC offset')
    try:
        parsed = FreshnessPolicy._timestamp(value)
    except OverflowError:
        parsed = None
    if parsed is None:
        raise ValueError(f'{name} must be a valid ISO timestamp')
    return parsed


def overlap_bounds(start, end, as_of=None):
    if start is None and end is None:
        return None
    if as_of is not None:
        raise ValueError('as_of and overlap filters cannot be combined')
    left = aware_timestamp(start, 'overlap_start') if start is not None else None
    right = aware_timestamp(end, 'overlap_end') if end is not None else None
    if left is not None and right is not None and left >= right:
        raise ValueError('overlap_start must precede overlap_end')
    return iso(left), iso(right)


def normalize(value, now=None, timezone=None):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('value required')
    zone = None
    if timezone is not None:
        if not isinstance(timezone, str):
            raise ValueError('timezone must be an IANA timezone name')
        try:
            zone = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError('timezone must be an IANA timezone name') from exc
    # Preserve the canonical legacy reference policy, but reject invalid input
    # instead of silently substituting the wall clock.
    if now is None:
        ref = datetime.now(dt_timezone.utc)
    elif isinstance(now, str) and DAY.fullmatch(now):
        ref = FreshnessPolicy._timestamp(now)
    else:
        ref = aware_timestamp(now, 'now')
    if ref is None:
        raise ValueError('now must be a valid ISO date or offset timestamp')
    raw = value.strip()
    v = raw.lower()
    result = dict(input=value, source_text=value, resolved=False,
                  normalized='unresolved:' + value, reference=iso(ref),
                  deterministic=True, policy_version=VERSION, confidence='unresolved',
                  confidence_calibrated=False, inferred=False,
                  provenance={'method': 'explicit-grammar', 'rule': None,
                              'source_span': [0, len(value)], 'timezone': timezone,
                              'timezone_usage': 'date_boundaries_only', 'endpoints': [],
                              'reference_source': 'caller' if now is not None else 'clock'})

    def endpoint(text, legacy=False):
        if DAY.fullmatch(text):
            if zone is None and not legacy:
                raise ValueError('date ranges require an explicit timezone')
            local = datetime.fromisoformat(text).replace(tzinfo=zone or dt_timezone.utc)
            # Calendar midnight can itself be skipped/ambiguous in some zones.
            # Refuse either case rather than picking a fold or inventing a time.
            utc = local.astimezone(dt_timezone.utc)
            if utc.astimezone(local.tzinfo).replace(tzinfo=None) != local.replace(tzinfo=None):
                raise ValueError('nonexistent calendar boundary')
            if local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset():
                raise ValueError('ambiguous calendar boundary')
            result['provenance']['endpoints'].append({'expression': text, 'normalized': iso(utc),
                'timezone_source': 'caller' if zone else 'legacy_utc_calendar_policy'})
            return utc
        utc = aware_timestamp(text, 'endpoint')
        result['provenance']['endpoints'].append({'expression': text, 'normalized': iso(utc),
                                                'timezone_source': 'explicit_offset'})
        return utc

    start = end = None
    kind = None
    inferred = False
    legacy = False
    try:
        if v == 'now':
            start = end = ref
            kind = 'instant'
        elif v in {'today', 'tomorrow', 'yesterday'}:
            day = ref.astimezone(zone or dt_timezone.utc).date() + timedelta(days={'today': 0, 'tomorrow': 1, 'yesterday': -1}[v])
            start = endpoint(day.isoformat(), legacy=True)
            end = endpoint((day + timedelta(days=1)).isoformat(), legacy=True)
            kind, inferred, legacy = 'day', True, True
        elif DAY.fullmatch(raw):
            start = endpoint(raw, legacy=True)
            end = endpoint((datetime.fromisoformat(raw).date() + timedelta(days=1)).isoformat(), legacy=True)
            kind, inferred, legacy = 'day', True, True
        elif STAMP.fullmatch(raw):
            start = end = endpoint(raw)
            kind = 'instant'
        else:
            period = re.fullmatch(r'from (.+) to (.+)', raw, re.I)
            boundary = re.fullmatch(r'(before|after|since|until|during|transition at) (.+)', raw, re.I)
            if period:
                start, end = endpoint(period[1]), endpoint(period[2])
                kind, inferred = 'period', True
            elif boundary:
                kind = boundary[1].lower()
                text = boundary[2]
                legacy = bool(DAY.fullmatch(text) and kind != 'transition at')
                point = endpoint(text, legacy=legacy)
                if kind in {'before', 'until'}:
                    end = point
                elif kind in {'after', 'since', 'transition at'}:
                    start = point
                elif kind == 'during' and DAY.fullmatch(text):
                    start = point
                    end = endpoint((datetime.fromisoformat(text).date() + timedelta(days=1)).isoformat(), legacy=legacy)
                else:
                    raise ValueError('unsupported during expression')
                inferred = True
            else:
                return result
        if kind != 'instant' and start is not None and end is not None and start >= end:
            raise ValueError('empty or reversed period')
    except (ValueError, OverflowError) as exc:
        # No partial endpoint proposal should look actionable after failure.
        result['provenance']['endpoints'] = []
        result['reason'] = str(exc)
        return result
    result.update(resolved=True, start=iso(start), end=iso(end), kind=kind,
                  inferred=inferred, confidence='rule_based' if inferred else 'explicit',
                  bounds='instant' if kind == 'instant' else '[start,end)',
                  normalized='relative:' + v if v in {'now', 'today', 'tomorrow', 'yesterday'} else (iso(start) or 'until:' + iso(end)))
    result['provenance'].update(rule=kind,
        timezone=timezone or ('UTC' if legacy else None),
        timezone_source='caller' if zone else ('legacy_utc_calendar_policy' if legacy else 'explicit_offset'),
        boundary_policy='after means inclusive start; until/before means exclusive end')
    return result
