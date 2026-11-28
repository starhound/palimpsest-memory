"""Small dependency-free measurement primitives with explicit units."""
import math


def bounded_int(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise ValueError('invalid ' + name)
    return value


def positive_number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError('invalid ' + name)
    return value


def percentile(values, quantile):
    """Nearest rank: sorted(values)[ceil(q*n)-1]; empty is unknown."""
    if not values:
        return None
    return sorted(values)[max(0, math.ceil(quantile * len(values)) - 1)]


def distribution(values):
    return {'p50': percentile(values, .5), 'p95': percentile(values, .95), 'samples': len(values)}


def context_bytes(rows):
    """Exact sum of retrieved content UTF-8 bytes, not prompt size or tokens."""
    return sum(len(row['content'].encode('utf-8')) for row in rows)
