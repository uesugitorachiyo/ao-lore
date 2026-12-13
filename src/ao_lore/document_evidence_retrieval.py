"""Deterministic bounded evidence-set selection over validated document IR."""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Any

from .document_evidence_contracts import MAX_GENERATION_DOCUMENTS


RETRIEVAL_VERSION = "evidence-sets-v4-revisions"
MAX_EVIDENCE_CHARACTERS = 20_000
MAX_EVIDENCE_UTF8_BYTES = 20_000
MAX_CANDIDATE_DOCUMENTS = MAX_GENERATION_DOCUMENTS
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_NAME = re.compile(r"(?:[A-Z][\w-]*)(?:\s+(?:[A-Z][\w-]*)){1,5}")
_STOP = frozenset("a an the and or of to in on at by for from with as is are was were be been this that these those what which where when why how please tell give show find list name include including across applicable applies apply specified before after since until exactly required requirement return full values value number numeric strings word only answer".split())
_DIRECTIVES = frozenset("return full values value number numeric strings word evaluation date only answer".split())
_HISTORY = re.compile(r"\b(?:original(?:ly)?|initial(?:ly)?|previous(?:ly)?|former(?:ly)?|before|first|historical)\b", re.I)
_REVISION = re.compile(
    r"\b(?:amend(?:ed|ment)?|revis(?:ed|ion)|correct(?:ed|ion)|effective|replac(?:e[ds]?|ing|ement)"
    r"|supersed(?:e[ds]?|ing)|chang(?:e[ds]?|ing)|switched|updated?|now|as of|takes over|is the new)\b", re.I)
_TENTATIVE = re.compile(
    r"\b(?:draft|propos(?:al|ed)|tentative|rumou?r|unapproved|not approved|pending approval"
    r"|speculation|not confirmed|suggest(?:ed|ion)|no decision)\b", re.I)
_ARCHIVED = re.compile(
    r"\b(?:archived|obsolete|outdated|withdrawn|out[- ]of[- ]date|for reference only"
    r"|historic(?:al)? only|keepsake|discard it)\b", re.I)
_NUMERIC = frozenset("price fee cost charge invoice quantity total sum response target limit elapsed hour hours effective amendment replace".split())
_COHORT = re.compile(r"\b(?:same|other|all|every|across|portfolio|cohort)\b", re.I)
_PROVIDER = re.compile(r"\b(?:provider|vendor|supplier|contractor)\b", re.I)
_ASSIGNMENT = re.compile(r"\b(?P<subject>[\w -]{1,80}?)\s+purchases\s+service\s+from\s+(?P<provider>[\w ._-]{1,80})\.?$", re.I)


@dataclass(frozen=True)
class Selection:
    pairs: tuple[tuple[dict[str, Any], dict[str, Any]], ...]
    qualifications: tuple[str, ...]
    incomplete: bool
    restricted: bool
    freshness_review: bool


def _normal(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().replace("_", " ")


def _term(word: str) -> str:
    # Fold regular English plurals consistently for relevance and access checks.
    if len(word) >= 5 and word.isascii() and word.isalpha() and word.endswith("s"):
        if word.endswith("ies"):
            return word[:-3] + "y"
        if not word.endswith(("ss", "us", "is")):
            return word[:-1]
    return word


def _tokens(value: str) -> frozenset[str]:
    return frozenset(_term(word) for word in _WORD.findall(_normal(value)) if word not in _STOP)


def _revision_weight(text: str, historical: bool) -> float:
    # Soft ranking only. Never infer a date, replace an earlier source, or
    # promote a block to "current" based on the words in its body.
    if _TENTATIVE.search(text) or _ARCHIVED.search(text):
        return -2.5
    if _REVISION.search(text):
        return -1.0 if historical else 2.5
    return 0.0


def _blocks(values: list[dict[str, Any]]):
    for value in values:
        yield value
        yield from _blocks(value.get("children", []))


def _subject(document: dict[str, Any]) -> str | None:
    for block in document["document_ir"]["blocks"][:2]:
        text = block["text"].lstrip("# ").strip()
        if block.get("type") == "heading" or block["text"].lstrip().startswith("#"):
            title = re.split(r"\s+[—–|]\s+|\s+-\s+", text, maxsplit=1)[0]
            return " ".join(_normal(title).split()) or None
    return None


def _query_subjects(prompt: str, subjects: set[str]) -> set[str]:
    text = " ".join(_normal(prompt).split())
    matches = []
    for subject in subjects:
        for match in re.finditer(r"(?<!\w)" + re.escape(subject) + r"(?!\w)", text):
            matches.append((match.start(), match.end(), subject))
    kept = []
    for start, end, subject in sorted(matches, key=lambda item: (-(item[1] - item[0]), item[0], item[2])):
        if not any(start < old_end and end > old_start for old_start, old_end, _ in kept):
            kept.append((start, end, subject))
    return {subject for _, _, subject in kept}


def _provider_cohort(documents, prompt, focused, limit):
    """Return exact blocks for explicit same-provider requests, or None."""
    if not (_COHORT.search(prompt) and _PROVIDER.search(prompt) and focused):
        return None
    assignments = []
    for document, blocks, subject in documents:
        if not subject:
            continue
        for block in blocks:
            for sentence in re.split(r"[\n]+|(?<=[.!?])\s+", block["text"].strip()):
                match = _ASSIGNMENT.search(sentence.strip())
                if match and _normal(match.group("subject")) == subject:
                    assignments.append((document, block, subject, _normal(match.group("provider"))))
                    break
    providers = {provider for _, _, subject, provider in assignments if subject in focused}
    if not providers:
        return Selection((), ("The requested provider assignment was not resolved in eligible source text; do not infer cohort membership.",), True, False, False)
    chosen = [(document, block) for document, block, subject, provider in assignments
              if provider in providers and (subject not in focused or not re.search(r"\bother\b", prompt, re.I))]
    chosen.sort(key=lambda item: (item[0]["document_id"], item[1]["id"]))
    selected, seen = [], set()
    chars = bytes_used = 0
    for document, block in chosen:
        key = (document["document_id"], block["id"])
        size = len(block["text"].encode("utf-8"))
        if key in seen or len(selected) >= limit:
            continue
        if chars + len(block["text"]) > MAX_EVIDENCE_CHARACTERS or bytes_used + size > MAX_EVIDENCE_UTF8_BYTES:
            continue
        selected.append((document, block)); seen.add(key); chars += len(block["text"]); bytes_used += size
    # Cohort membership alone cannot support an owner, quantity, price, or
    # effective-term question. Add only fact-bearing blocks from the already
    # resolved members; never widen to a document that merely mentions a provider.
    members = {subject for _, _, subject, provider in assignments if provider in providers}
    member_prefixes = {document["source_id"].split("-", 1)[0] for document, _, subject, provider in assignments if subject in members and provider in providers}
    owner_query = bool(re.search(r"\b(?:owner|accountable|responsible)\b", prompt, re.I))
    invoice_query = bool(re.search(r"\b(?:quantity|price|unit|total|sum|invoice|effective)\b", prompt, re.I))
    fact_request = bool(terms := _tokens(prompt))
    for document, blocks, subject in documents:
        same_member_family = document["source_id"].split("-", 1)[0] in member_prefixes
        if not fact_request or not (subject in members or same_member_family):
            continue
        for block in blocks:
            text = block["text"]
            owner_fact = re.search(r"\b(?:owner|accountable|responsible)\b", text, re.I)
            invoice_fact = re.search(r"\d", text) and re.search(r"\b(?:price|quantity|unit|effective|amend|takes effect)\b", text, re.I)
            if not ((owner_query and owner_fact) or (invoice_query and invoice_fact)):
                continue
            key = (document["document_id"], block["id"])
            size = len(text.encode("utf-8"))
            if key in seen or len(selected) >= limit:
                continue
            if chars + len(text) > MAX_EVIDENCE_CHARACTERS or bytes_used + size > MAX_EVIDENCE_UTF8_BYTES:
                continue
            selected.append((document, block)); seen.add(key); chars += len(text); bytes_used += size
    freshness = any(document["freshness_status"] != "current" for document, _ in selected)
    return Selection(tuple(selected), ("Provider-cohort navigation uses explicit source assignments; membership is not semantically certified.",), False, False, freshness)


def select_document_blocks(current: dict[str, Any], prompt: str, limit: int) -> Selection:
    """Return only original blocks; selection never opens files or uses providers."""
    terms = _tokens(prompt)
    phrase = " ".join(_WORD.findall(_normal(prompt)))
    if not terms:
        return Selection((), (), False, False, False)
    documents = []
    all_documents = []
    for document in current["documents"]:
        blocks = list(_blocks(document["document_ir"]["blocks"]))
        all_documents.append((document, blocks, _subject(document)))
    known_subjects = {subject for _, _, subject in all_documents if subject}
    focused = _query_subjects(prompt, known_subjects)
    restricted = False
    for document, blocks, subject in all_documents:
        if document["sensitivity"] == "restricted":
            # A named subject is a safety boundary: an unrelated restricted
            # document must not turn a public answer into a refusal merely
            # because both documents contain a common query word.
            if focused and subject in focused:
                restricted = True
            elif not focused and any(terms.intersection(_tokens(block["text"])) for block in blocks):
                restricted = True
            continue
        documents.append((document, blocks, subject))
    if restricted:
        return Selection((), (), True, True, False)
    cohort = _provider_cohort(documents, prompt, focused, limit)
    if cohort is not None:
        return cohort
    candidates = [(document, blocks, subject) for document, blocks, subject in documents
                  if not focused or subject in focused]
    if not candidates:
        candidates = documents
    # The generation contract bounds the scan. An identifier prefix has no
    # bearing on relevance. Count each query term at most once per document.
    frequency: Counter[str] = Counter()
    for _, blocks, _ in candidates:
        present = set()
        for block in blocks:
            present.update(terms.intersection(_tokens(block["text"])))
        frequency.update(present)
    weights = {word: max(0.5, math.log1p((len(candidates) - n + .5) / (n + .5)))
               for word, n in frequency.items()}
    historical = bool(_HISTORY.search(prompt))
    explicit_status = bool(_TENTATIVE.search(prompt) or _ARCHIVED.search(prompt))
    ranked: list[tuple[float, int, dict[str, Any], dict[str, Any]]] = []
    freshness = False
    for document, blocks, subject in candidates:
        if document["freshness_status"] != "current":
            freshness = True
        subject_terms = _tokens(subject or "")
        content_terms = terms - subject_terms - _DIRECTIVES
        for ordinal, block in enumerate(blocks):
            block_terms = _tokens(block["text"])
            overlap = content_terms.intersection(block_terms) or terms.intersection(block_terms)
            if not overlap:
                continue
            score = math.fsum(weights[term] for term in sorted(overlap))
            text = block["text"]
            if phrase and phrase in " ".join(_WORD.findall(_normal(text))):
                score += 10.0
            heading = block.get("type") == "heading" or text.lstrip().startswith("#")
            if terms.intersection(_NUMERIC) and re.search(r"\d", text):
                score += 2.0
            if not explicit_status:
                score += _revision_weight(text, historical)
            if heading:
                score *= .12
            ranked.append((score, ordinal, document, block))
    ranked.sort(key=lambda item: (-item[0], item[2]["document_id"], item[1], item[3]["id"]))
    per_document: set[str] = set()
    selected_ids: set[tuple[str, str]] = set()
    selected: list[tuple[dict[str, Any], dict[str, Any]]] = []
    characters = bytes_used = 0
    incomplete = False
    for diversity in (True, False):
        for _, _, document, block in ranked:
            identity = (document["document_id"], block["id"])
            if identity in selected_ids:
                continue
            if diversity and document["document_id"] in per_document:
                continue
            text = block["text"]
            size = len(text.encode("utf-8"))
            if len(selected) >= limit:
                break
            if characters + len(text) > MAX_EVIDENCE_CHARACTERS or bytes_used + size > MAX_EVIDENCE_UTF8_BYTES:
                incomplete = True
                continue
            selected.append((document, block))
            selected_ids.add(identity)
            per_document.add(document["document_id"])
            characters += len(text)
            bytes_used += size
        if len(selected) >= limit:
            break
    qualifications = ("Evidence-set selection reached a bounded retrieval budget; evidence may be incomplete.",) if incomplete else ()
    return Selection(tuple(selected), qualifications, incomplete, False, freshness)
