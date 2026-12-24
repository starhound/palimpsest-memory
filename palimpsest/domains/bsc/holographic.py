"""Native Binary Spatter Code HDC/VSA primitives using standard-library integers.

SHAKE-256 assigns pseudorandom atoms; XOR binding is reversible. Text encoding
and similarity underpin the bounded native_hms core used by public hybrid
retrieval. These are not learned embeddings or general paraphrase guarantees.
Association/sequence/cleanup utilities remain separately experimental; their
availability must not be confused with evidence-authoritative retrieval.
"""
from hashlib import shake_256

DEFAULT_DIMENSIONS = 8192


def _dimensions(dimensions):
    if type(dimensions) is not int or dimensions < 256:
        raise ValueError("dimensions must be an integer >= 256 (odd sizes allowed)")
    return dimensions


def _vector(value, dimensions):
    if type(value) is not int or value < 0 or value.bit_length() > dimensions:
        raise ValueError("vector must be a nonnegative integer within dimensions")
    return value


def atomic(symbol: str, dimensions: int = DEFAULT_DIMENSIONS) -> int:
    """Expand a case-sensitive symbol into a full deterministic binary vector."""
    _dimensions(dimensions)
    raw = shake_256(b"palimpsest:bsc:atomic:v1\0" + symbol.encode("utf-8"))
    return int.from_bytes(raw.digest((dimensions + 7) // 8), "big") & ((1 << dimensions) - 1)


def bind(a: int, b: int) -> int:
    """XOR binding; bind(bind(a, b), b) == a. No role ordering is implied."""
    if type(a) is not int or type(b) is not int or a < 0 or b < 0:
        raise ValueError("binding requires nonnegative integer vectors")
    return a ^ b


def similarity(a: int, b: int, dimensions: int = DEFAULT_DIMENSIONS) -> float:
    """Bipolar Hamming similarity in [-1, 1]; independent vectors center on 0."""
    _dimensions(dimensions)
    _vector(a, dimensions)
    _vector(b, dimensions)
    return 1.0 - 2.0 * (a ^ b).bit_count() / dimensions


def bundle(vectors, dimensions: int = DEFAULT_DIMENSIONS) -> int:
    """Majority vote with permutation-invariant, content-derived tie bits.

    Repeated vectors count as repeated votes. Empty input is undefined and
    rejected. Ties use SHAKE-256 of the sorted multiset, not a biased all-zero
    or globally shared tie vector. This operation is not associative.
    Bit-sliced integer counters avoid a Python loop over every vector bit.
    """
    _dimensions(dimensions)
    values = [_vector(v, dimensions) for v in vectors]
    if not values:
        raise ValueError("cannot bundle an empty collection")
    planes = []
    for value in values:
        carry = value
        for i in range(len(planes)):
            planes[i], carry = planes[i] ^ carry, planes[i] & carry
        if carry:
            planes.append(carry)
    mask = (1 << dimensions) - 1
    greater, equal = 0, mask
    threshold = len(values) // 2
    # Include threshold's high bits even when every input vector is zero.
    for i in reversed(range(max(len(planes), threshold.bit_length()))):
        plane = planes[i] if i < len(planes) else 0
        if (threshold >> i) & 1:
            equal &= plane
        else:
            greater |= equal & plane
            equal &= ~plane & mask
    if len(values) % 2 == 0:
        digest = shake_256(f"palimpsest:bsc:tie:v1:{dimensions}:{len(values)}:".encode())
        size = (dimensions + 7) // 8
        for value in sorted(values):
            digest.update(value.to_bytes(size, "big"))
        greater |= equal & int.from_bytes(digest.digest(size), "big")
    return greater & mask


def encode_text(text: str, dimensions: int = DEFAULT_DIMENSIONS) -> int:
    """Normalize and encode text into a deterministic document vector.

    Converts to lowercase, splits into words ignoring punctuation, and bundles:
    1. Word identity vectors: atomic("word:" + word)
    2. Case-insensitive character trigrams: atomic("trigram:_" + trigram + "_")
       where trigrams are pulled from a single normalized space-padded string.
    This preserves partial or noisy cues via deterministic majority bundling.
    """
    _dimensions(dimensions)
    if not isinstance(text, str):
        raise TypeError("text must be a string")

    # Simple word normalization: keep lowercase alphanumeric characters and whitespace
    normalized = "".join(c if c.isalnum() or c.isspace() else " " for c in text.lower())
    words = [w for w in normalized.split() if w]
    if not words:
        raise ValueError("text must contain at least one alphanumeric word")

    # Character trigrams from a single space-joined normalized string
    joined = " " + " ".join(words) + " "
    trigrams = [joined[i : i + 3] for i in range(len(joined) - 2)]

    # Reuse deterministic expansions only within this text/dimension call.
    # Keep every repeated vote: deduplicating votes would change the vector.
    atoms = {}
    vectors = []
    for w in words:
        symbol = f"word:{w}"
        if symbol not in atoms:
            atoms[symbol] = atomic(symbol, dimensions)
        vectors.append(atoms[symbol])
    for t in trigrams:
        symbol = f"trigram:{t}"
        if symbol not in atoms:
            atoms[symbol] = atomic(symbol, dimensions)
        vectors.append(atoms[symbol])

    return bundle(vectors, dimensions)


class HolographicIndex:
    """Experimental VSA holographic index for symbol/key-value associations.

    This index does NOT learn representations; it only provides an invertible BSC binding.
    No guarantee of paraphrase, synonym, or phrase awareness is implied. Only atomic and bound retrieval works; use at your own risk for general retrieval.
    """
    def __init__(self, dimensions: int = DEFAULT_DIMENSIONS):
        self.dimensions = _dimensions(dimensions)
        self.records = []  # Each is (subj, rel, val, bound)

    def encode(self, text: str) -> int:
        return encode_text(text, self.dimensions)

    def score(self, query: str, text: str) -> float:
        return similarity(self.encode(query), self.encode(text), self.dimensions)

    def associate(self, subject: str, relation: str, value: str):
        s = atomic(f"index-subject:{subject}", self.dimensions)
        r = atomic(f"index-relation:{relation}", self.dimensions)
        v = atomic(f"index-value:{value}", self.dimensions)
        binding = bind(bind(s, r), v)
        self.records.append((subject, relation, value, binding))

    def recall(self, subject: str, relation: str, candidates: list[str]):
        if not candidates:
            raise ValueError("candidates must be non-empty")
        s = atomic(f"index-subject:{subject}", self.dimensions)
        r = atomic(f"index-relation:{relation}", self.dimensions)
        sr = bind(s, r)
        results = []
        found = False
        for (subj, rel, val, bound) in self.records:
            if subj == subject and rel == relation:
                found = True
                for c in candidates:
                    v_c = atomic(f"index-value:{c}", self.dimensions)
                    recovered = bind(bound, sr)
                    score = similarity(recovered, v_c, self.dimensions)
                    results.append((c, score))
        if not found:
            results = [(c, 0.0) for c in candidates]
        # Descending order
        return sorted(results, key=lambda x: -x[1])
# ---------------------------------------------------------------------------
# Permutation operators (circular bit rotation)
# ---------------------------------------------------------------------------
def permute(v: int, n: int = 1, dimensions: int = DEFAULT_DIMENSIONS) -> int:
    """Circular left rotation of the d-bit vector by n positions.

    Bit j of the input moves to bit (j + n) mod d, wrapping around the top.
    permute(v, 0) == v and permute(v, n) == permute(v, n mod d). Rotating a
    pseudorandom vector by a small nonzero count yields a near-orthogonal
    vector, which is what makes position tagging work.
    """
    d = _dimensions(dimensions)
    _vector(v, d)
    if type(n) is not int or n < 0:
        raise ValueError("rotation count must be a nonnegative integer")
    n %= d
    if n == 0:
        return v
    mask = (1 << d) - 1
    return ((v << n) | (v >> (d - n))) & mask


def unpermute(v: int, n: int = 1, dimensions: int = DEFAULT_DIMENSIONS) -> int:
    """Inverse circular rotation: unpermute(permute(v, n), n) == v."""
    d = _dimensions(dimensions)
    _vector(v, d)
    if type(n) is not int or n < 0:
        raise ValueError("rotation count must be a nonnegative integer")
    n %= d
    if n == 0:
        return v
    mask = (1 << d) - 1
    return ((v >> n) | (v << (d - n))) & mask


def encode_sequence(items, dimensions: int = DEFAULT_DIMENSIONS) -> int:
    """Bundle position-permuted atoms so that item order is preserved.

    The item at position i (0-based) is rotated by i bits before bundling, so
    the sequence (a, b, c) encodes differently from (b, a, c): every
    position-tagged component differs. String items are expanded with
    atomic(); integer items are used as vectors directly. The empty sequence
    is undefined and rejected.
    """
    d = _dimensions(dimensions)
    if isinstance(items, (str, bytes)):
        raise TypeError("items must be an iterable of symbols or vectors, not a bare string")
    try:
        items = list(items)
    except TypeError:
        raise TypeError("items must be an iterable of symbols or vectors")
    if not items:
        raise ValueError("cannot encode an empty sequence")
    vectors = []
    for position, item in enumerate(items):
        vec = atomic(item, d) if isinstance(item, str) else _vector(item, d)
        if position:
            vec = permute(vec, position, d)
        vectors.append(vec)
    return bundle(vectors, d)


# ---------------------------------------------------------------------------
# Sylvester-Hadamard codebook cleanup via fast Walsh-Hadamard transform
# ---------------------------------------------------------------------------
def codeword(dimensions: int, index: int) -> int:
    """Materialize row `index` of the Sylvester Hadamard sign matrix.

    Bit j of the returned vector is 1 when (-1) ** popcount(index & j) is +1
    and 0 otherwise, so the bipolar expansions of any two distinct rows are
    exactly orthogonal and every row except row 0 is balanced. No codebook is
    stored anywhere; rows are regenerated deterministically on demand.
    """
    if type(dimensions) is not int or dimensions < 2 or dimensions & (dimensions - 1):
        raise ValueError("dimensions must be a power of two >= 2")
    if type(index) is not int or not 0 <= index < dimensions:
        raise ValueError("index must be an integer in [0, dimensions)")
    bits = 0
    for j in range(dimensions):
        if (index & j).bit_count() % 2 == 0:
            bits |= 1 << j
    return bits


def _fwht(x):
    """In-place fast Walsh-Hadamard transform, Sylvester (dyadic) ordering.

    After the call, x[i] == sum_j (-1)**popcount(i & j) * x_in[j], computed
    with N log N butterfly updates instead of an N x N matrix product.
    """
    n = len(x)
    h = 1
    while h < n:
        for block in range(0, n, h * 2):
            for j in range(block, block + h):
                a, b = x[j], x[j + h]
                x[j] = a + b
                x[j + h] = a - b
        h *= 2
    return x


class FastCleanup:
    """Clean-up memory over an implicit Sylvester Hadamard codebook.

    The codebook is never materialized: the bipolar dot product between the
    query and codeword i equals entry i of the Walsh-Hadamard transform of
    the query's bipolar expansion, so a single O(N log N) FWHT scores every
    codeword at once.
    """

    def __init__(self, dimensions: int = DEFAULT_DIMENSIONS):
        if type(dimensions) is not int or dimensions < 2 or dimensions & (dimensions - 1):
            raise ValueError("dimensions must be a power of two >= 2")
        self.dimensions = dimensions

    def similarities(self, noisy: int) -> list[float]:
        """Similarity of `noisy` against every codeword, via one FWHT."""
        d = self.dimensions
        _vector(noisy, d)
        x = [2 * ((noisy >> j) & 1) - 1 for j in range(d)]
        _fwht(x)
        return [value / d for value in x]

    def cleanup(self, noisy: int, k: int = 1) -> list[int]:
        """Indices of the top-k best-matching codewords (ties broken by index)."""
        d = self.dimensions
        if type(k) is not int or not 1 <= k <= d:
            raise ValueError("k must be an integer in [1, dimensions]")
        sims = self.similarities(noisy)
        return sorted(range(d), key=lambda i: (-sims[i], i))[:k]
