"""Deduplication primitives: URL normalization, URL hash, title SimHash.

Level 1  — exact URL duplicate: normalize URL (strip tracking params, unify
           scheme/host case, drop fragment/trailing slash) then sha256.
Level 2  — near duplicate title: normalize title (NFKC, drop punctuation /
           whitespace) then 64-bit SimHash over char-bigrams; hamming
           distance <= SIMHASH_THRESHOLD counts as the same story.
Level 3  — merge, don't drop: duplicates fold their source into the existing
           item's `sources` list instead of being rejected (handled in
           ingest_service).
"""
from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
import hashlib
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SIMHASH_THRESHOLD = 6
CONTAINMENT_MIN_LEN = 8

_TRACKING_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "spm", "from", "ref", "ref_src", "source", "fbclid", "gclid",
    "dclid", "msclkid", "_t", "timestamp", "share_token", "track_id",
})

# 7 disjoint bit-bands covering all 64 bits (9+9+9+9+9+9+10 = 64).
# By the Pigeonhole Principle, hamming(a, b) <= 6 guarantees >= 1 exact band match.
_SIMHASH_BANDS: tuple[tuple[int, int], ...] = (
    (0, 0x1FF),
    (9, 0x1FF),
    (18, 0x1FF),
    (27, 0x1FF),
    (36, 0x1FF),
    (45, 0x1FF),
    (54, 0x3FF),
)


def normalize_url(url: str) -> str:
    parts = urlsplit(url.strip())
    scheme = "https" if parts.scheme.lower() in ("http", "https") else parts.scheme.lower()
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/") or "/"
    query = urlencode(
        sorted(
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in _TRACKING_PARAMS
        )
    )
    return urlunsplit((scheme, netloc, path, query, ""))


def url_hash(url: str) -> str:
    return hashlib.sha256(normalize_url(url).encode()).hexdigest()


_PUNCT = re.compile(
    r"[\s　，。！？；：、「」『』（）()【】《》〈〉—\-–_|·…,.!?;:'\"()\[\]<>/@#&*+=~^%$]+"
)


def normalize_title(title: str) -> str:
    t = unicodedata.normalize("NFKC", title).lower()
    return _PUNCT.sub("", t)


def _tokens(text: str) -> list[str]:
    # char bigrams — works for CJK without a segmenter
    if len(text) <= 2:
        return [text] if text else []
    return [text[i : i + 2] for i in range(len(text) - 1)]


@lru_cache(maxsize=65536)
def _token_hash64(tok: str) -> int:
    return int.from_bytes(hashlib.md5(tok.encode()).digest()[:8], "big")


def simhash64(text: str) -> int:
    """Unsigned 64-bit SimHash of normalized text."""
    toks = _tokens(text)
    if not toks:
        return 0
    weights = [0] * 64
    for tok in toks:
        h = _token_hash64(tok)
        for i in range(64):
            if (h >> i) & 1:
                weights[i] += 1
            else:
                weights[i] -= 1
    out = 0
    for i, w in enumerate(weights):
        if w > 0:
            out |= 1 << i
    return out


def title_simhash(title: str) -> int:
    return simhash64(normalize_title(title))


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def to_signed64(h: int) -> int:
    """Store unsigned 64-bit hash in a signed BIGINT column."""
    return h if h < 2**63 else h - 2**64


def from_signed64(v: int) -> int:
    return v if v >= 0 else v + 2**64


def titles_contain_match(norm_a: str, norm_b: str) -> bool:
    if len(norm_a) <= len(norm_b):
        shorter, longer = norm_a, norm_b
    else:
        shorter, longer = norm_b, norm_a
    return len(shorter) >= CONTAINMENT_MIN_LEN and shorter in longer


class TitleDedupIndex:
    """Exact O(1)-amortized index for SimHash (hamming <= 6) + substring containment (>= 8 chars).

    Guaranteed zero false negatives and exact first-match order equivalence with
    linear scan over the indexed rows.
    """

    __slots__ = ("_entries", "_bands", "_by_prefix8", "_by_aligned4")

    def __init__(self, rows: list[tuple[int, str, int]] | None = None) -> None:
        # Each entry: (item_id, norm_title, unsigned_simhash)
        self._entries: list[tuple[int, str, int]] = []
        self._bands: tuple[dict[int, list[int]], ...] = tuple(defaultdict(list) for _ in range(7))
        self._by_prefix8: dict[str, list[int]] = defaultdict(list)
        self._by_aligned4: dict[str, list[int]] = defaultdict(list)
        if rows:
            for item_id, existing_title, stored_signed in rows:
                self.add(item_id, existing_title, from_signed64(stored_signed))

    def add(self, item_id: int, title: str, unsigned_simhash: int) -> None:
        norm = normalize_title(title)
        if not norm:
            return
        idx = len(self._entries)
        self._entries.append((item_id, norm, unsigned_simhash))
        bands = self._bands
        for band_i, (shift, mask) in enumerate(_SIMHASH_BANDS):
            bands[band_i][(unsigned_simhash >> shift) & mask].append(idx)
        nlen = len(norm)
        if nlen >= CONTAINMENT_MIN_LEN:
            self._by_prefix8[norm[:CONTAINMENT_MIN_LEN]].append(idx)
            by_aligned4 = self._by_aligned4
            for k in range(0, nlen - 3, 4):
                by_aligned4[norm[k : k + 4]].append(idx)

    def find_match_id(self, title: str, unsigned_simhash: int) -> int | None:
        norm = normalize_title(title)
        if not norm:
            return None
        candidates: set[int] = set()
        bands = self._bands
        for band_i, (shift, mask) in enumerate(_SIMHASH_BANDS):
            bucket = bands[band_i].get((unsigned_simhash >> shift) & mask)
            if bucket:
                candidates.update(bucket)

        nlen = len(norm)
        if nlen >= CONTAINMENT_MIN_LEN:
            by_prefix8 = self._by_prefix8
            for i in range(nlen - CONTAINMENT_MIN_LEN + 1):
                bucket = by_prefix8.get(norm[i : i + CONTAINMENT_MIN_LEN])
                if bucket:
                    candidates.update(bucket)
            by_aligned4 = self._by_aligned4
            for offset in range(4):
                bucket = by_aligned4.get(norm[offset : offset + 4])
                if bucket:
                    candidates.update(bucket)

        if not candidates:
            return None

        entries = self._entries
        for idx in sorted(candidates):
            item_id, existing_norm, existing_hash = entries[idx]
            if (unsigned_simhash ^ existing_hash).bit_count() <= SIMHASH_THRESHOLD:
                return item_id
            if titles_contain_match(norm, existing_norm):
                return item_id
        return None
