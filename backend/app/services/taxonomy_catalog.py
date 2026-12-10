"""Versioned editorial vocabulary with precompiled O(1) lookup and matching indexes."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import re

import yaml

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ORG_RE = re.compile(r"农科院|农业科学院|研究所$|大学$")
_LATIN_WORD_RE = re.compile(r"[a-z0-9]+")
_HAS_ASCII_ALNUM_RE = re.compile(r"[A-Za-z0-9]")

AGRICULTURE_TERMS: tuple[str, ...] = (
    "农业", "农田", "农村", "农户", "农产品", "作物", "粮食", "农科", "园艺", "畜牧", "水产", "种业",
    "农技", "农机", "施肥", "植保", "饲料", "饲草", "种质资源", "农业保险", "耕地", "种养循环",
    "agriculture", "agricultural", "farming", "farmland", "crop", "smallholder", "rural", "livestock", "aquaculture",
    "plant phenotyping", "plant breeding", "germplasm", "fertilizer", "agricultural extension",
)


@lru_cache(maxsize=2048)
def _latin_pattern(term_cf: str) -> re.Pattern[str]:
    return re.compile(r"(?<![a-z0-9])" + re.escape(term_cf) + r"(?![a-z0-9])")


@lru_cache(maxsize=1)
def catalog() -> dict:
    data = yaml.safe_load((Path(__file__).parents[1] / "taxonomy.yaml").read_text(encoding="utf-8"))
    nodes = data["topics"]
    codes = {n["code"] for n in nodes}
    slugs = {n["slug"] for n in nodes}
    if len(codes) != len(nodes) or len(slugs) != len(nodes):
        raise ValueError("主题 code 和 slug 必须唯一")
    parents = {n["code"]: n.get("parent_code") for n in nodes}
    for node in nodes:
        parent = node.get("parent_code")
        if parent and (parent not in parents or parents[parent]):
            raise ValueError("主题只允许两级，父级必须存在")
    aliases = data.get("aliases", {})
    if any(name == target or target in aliases for name, target in aliases.items()):
        raise ValueError("别名必须直接指向规范词，不能形成链或循环")
    return data


@dataclass(frozen=True)
class TopicIndexEntry:
    code: str
    text_terms: tuple[str, ...]
    text_terms_set: frozenset[str]
    terms_set: frozenset[str]
    requires_any_cf: tuple[str, ...]


class TermMatcher:
    """Single-pass exact multi-term matcher equivalent to per-term `text_matches`."""

    __slots__ = (
        "_cjk_by_first",
        "_cjk_first_chars",
        "_latin_single_map",
        "_latin_single_words",
        "_latin_multi_by_anchor",
        "_latin_multi_anchors",
        "_latin_no_anchor",
    )

    def __init__(self, terms: set[str] | list[str] | tuple[str, ...]) -> None:
        cjk_by_first: dict[str, list[str]] = defaultdict(list)
        latin_single_map: dict[str, list[str]] = defaultdict(list)
        latin_multi_entries: list[tuple[str, re.Pattern[str], list[str]]] = []
        latin_no_anchor: list[tuple[str, re.Pattern[str]]] = []

        for term in dict.fromkeys(terms):
            if not term:
                continue
            if _CJK_RE.search(term):
                cjk_by_first[term[0]].append(term)
            else:
                cf = term.casefold()
                words = _LATIN_WORD_RE.findall(cf)
                if len(words) == 1 and words[0] == cf:
                    latin_single_map[cf].append(term)
                elif words:
                    latin_multi_entries.append((term, _latin_pattern(cf), words))
                else:
                    latin_no_anchor.append((term, _latin_pattern(cf)))

        # Pick the rarest/longest word token as anchor to minimize regex checks.
        anchor_freq: dict[str, int] = defaultdict(int)
        for _, _, words in latin_multi_entries:
            for w in set(words):
                anchor_freq[w] += 1
        latin_multi_by_anchor: dict[str, list[tuple[str, re.Pattern[str]]]] = defaultdict(list)
        for term, pat, words in latin_multi_entries:
            anchor = min(set(words), key=lambda w: (anchor_freq[w], -len(w), w))
            latin_multi_by_anchor[anchor].append((term, pat))

        self._cjk_by_first = {k: tuple(v) for k, v in cjk_by_first.items()}
        self._cjk_first_chars = frozenset(self._cjk_by_first)
        self._latin_single_map = {k: tuple(v) for k, v in latin_single_map.items()}
        self._latin_single_words = frozenset(self._latin_single_map)
        self._latin_multi_by_anchor = {k: tuple(v) for k, v in latin_multi_by_anchor.items()}
        self._latin_multi_anchors = frozenset(self._latin_multi_by_anchor)
        self._latin_no_anchor = tuple(latin_no_anchor)

    def match_all(self, text: str) -> set[str]:
        if not text:
            return set()
        hits: set[str] = set()
        cjk_candidates = self._cjk_first_chars.intersection(text)
        if cjk_candidates:
            grape_text: str | None = None
            by_first = self._cjk_by_first
            for ch in cjk_candidates:
                for term in by_first[ch]:
                    if term == "葡萄":
                        if grape_text is None:
                            grape_text = text.replace("葡萄糖", "")
                        if "葡萄" in grape_text:
                            hits.add(term)
                    elif term in text:
                        hits.add(term)

        if _HAS_ASCII_ALNUM_RE.search(text) is not None:
            folded = text.casefold()
            words = set(_LATIN_WORD_RE.findall(folded))
            single_hits = words & self._latin_single_words
            if single_hits:
                smap = self._latin_single_map
                for w in single_hits:
                    hits.update(smap[w])
            multi_hits = words & self._latin_multi_anchors
            if multi_hits:
                mmap = self._latin_multi_by_anchor
                for anchor in multi_hits:
                    for term, pat in mmap[anchor]:
                        if pat.search(folded) is not None:
                            hits.add(term)
            if self._latin_no_anchor:
                for term, pat in self._latin_no_anchor:
                    if pat.search(folded) is not None:
                        hits.add(term)
        elif self._latin_no_anchor:
            folded = text.casefold()
            for term, pat in self._latin_no_anchor:
                if pat.search(folded) is not None:
                    hits.add(term)
        return hits


@dataclass(frozen=True)
class CatalogIndex:
    source_id: int
    version: str
    aliases: dict[str, str]
    equivalents: dict[str, tuple[str, ...]]
    hidden_tags: frozenset[str]
    technologies: frozenset[str]
    regions: frozenset[str]
    org_canonicals: frozenset[str]
    known_terms: frozenset[str]
    definitions: dict[str, dict]
    topic_refs: dict[str, dict]
    topic_codes_map: dict[str, tuple[str, ...]]
    entries: dict[str, TopicIndexEntry]
    text_term_to_topics: dict[str, tuple[str, ...]]
    tag_term_to_topics: dict[str, tuple[str, ...]]
    matcher: TermMatcher
    agriculture_terms: frozenset[str]


_cached_index: CatalogIndex | None = None


def catalog_index() -> CatalogIndex:
    global _cached_index
    if _cached_index is not None:
        return _cached_index
    data = catalog()

    aliases: dict[str, str] = data.get("aliases", {})
    rev_aliases: dict[str, list[str]] = defaultdict(list)
    for alias, target in aliases.items():
        rev_aliases[target].append(alias)
    equivalents = {target: (target, *alist) for target, alist in rev_aliases.items()}

    nodes = data["topics"]
    definitions = {n["code"]: n for n in nodes}
    children_by_parent: dict[str, list[str]] = defaultdict(list)
    for n in nodes:
        parent = n.get("parent_code")
        if parent:
            children_by_parent[parent].append(n["code"])

    topic_refs: dict[str, dict] = {}
    topic_codes_map: dict[str, tuple[str, ...]] = {}
    entries: dict[str, TopicIndexEntry] = {}
    known_terms: set[str] = set()
    text_term_to_topics: dict[str, list[str]] = defaultdict(list)
    tag_term_to_topics: dict[str, list[str]] = defaultdict(list)
    all_text_terms: list[str] = list(AGRICULTURE_TERMS)

    for n in nodes:
        code = n["code"]
        parent_code = n.get("parent_code")
        parent = definitions.get(parent_code) if parent_code else None
        path = f"/topic/{parent['slug']}/{n['slug']}" if parent else f"/topic/{n['slug']}"
        topic_refs[code] = {
            "code": code,
            "slug": n["slug"],
            "name": n["name"],
            "path": path,
            "parent_code": parent_code,
        }
        subtree = (code, *children_by_parent.get(code, ()))
        topic_codes_map[code] = subtree
        topic_codes_map[n["slug"]] = subtree

        t_terms = tuple(n.get("text_terms", ()))
        terms_set = frozenset(n.get("terms", ()))
        req_cf = tuple(t.casefold() for t in n.get("requires_any", ()))
        entries[code] = TopicIndexEntry(
            code=code,
            text_terms=t_terms,
            text_terms_set=frozenset(t_terms),
            terms_set=terms_set,
            requires_any_cf=req_cf,
        )
        known_terms.update(terms_set)
        all_text_terms.extend(t_terms)
        for tt in t_terms:
            text_term_to_topics[tt].append(code)
        for tg in terms_set:
            tag_term_to_topics[tg].append(code)

    _cached_index = CatalogIndex(
        source_id=id(data),
        version=data["version"],
        aliases=aliases,
        equivalents=equivalents,
        hidden_tags=frozenset(data["hidden_tags"]),
        technologies=frozenset(data["technologies"]),
        regions=frozenset(data["regions"]),
        org_canonicals=frozenset(aliases.values()),
        known_terms=frozenset(known_terms),
        definitions=definitions,
        topic_refs=topic_refs,
        topic_codes_map=topic_codes_map,
        entries=entries,
        text_term_to_topics={k: tuple(v) for k, v in text_term_to_topics.items()},
        tag_term_to_topics={k: tuple(v) for k, v in tag_term_to_topics.items()},
        matcher=TermMatcher(all_text_terms),
        agriculture_terms=frozenset(AGRICULTURE_TERMS),
    )
    return _cached_index


def clear_cache() -> None:
    global _cached_index
    _cached_index = None
    catalog.cache_clear()
    tag_properties.cache_clear()
    _latin_pattern.cache_clear()


def canonical_name(name: str) -> str:
    idx = _cached_index or catalog_index()
    return idx.aliases.get(name, name)


def equivalent_names(name: str) -> list[str]:
    idx = _cached_index or catalog_index()
    canonical = idx.aliases.get(name, name)
    eq = idx.equivalents.get(canonical)
    return list(eq) if eq is not None else [canonical]


@lru_cache(maxsize=4096)
def tag_properties(name: str) -> tuple[str, str]:
    idx = _cached_index or catalog_index()
    if name in idx.hidden_tags:
        return "keyword", "hidden"
    if name in idx.technologies:
        return "technology", "active"
    if name in idx.regions:
        return "region", "active"
    if name in idx.org_canonicals:
        return "organization", "active"
    if _ORG_RE.search(name):
        return "organization", "candidate"
    return "keyword", "active" if name in idx.known_terms else "candidate"


def text_matches(term: str, text: str) -> bool:
    """Latin tokens need word boundaries: 'rice' must not match 'price'."""
    if _CJK_RE.search(term):
        if term == "葡萄":
            text = text.replace("葡萄糖", "")
        return term in text
    return _latin_pattern(term.casefold()).search(text.casefold()) is not None
