"""Deterministic HTML-first statutory extraction, PDF fallback, CMap gate, and review queue (T-04).

Lifecycle & Architectural Boundaries:
- Reads immutable staged snapshots with single-open exact SHA-256 verification (no TOCTOU reopen).
- HTML DOM extraction is primary (`ADR-002`); PDF extraction via PyMuPDF is secondary with
  conservative CMap corruption detection and mandatory human-review quarantine (`RV-03`).
- Produces deterministic intermediate `ExtractionBundle` artifacts stored in private staging
  (`data/.acquisition/extracted/`) without mutating `data/official_sources/` or auto-promoting
  any `publication_state` to `VERIFIED_PUBLISHABLE`.
- Enforces strict isolation between consolidated texts and historical Gazette 712 sources, and
  separates caller-requested edition classification from verified historical provenance.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import unicodedata
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from ..models import AuthenticityTier, LegalSource, RedistributionClearance
from .acquisition import SourceRole
from .normalizer import ARABIC_NORMALIZER_VERSION, normalize_arabic_search
from .storage import (
    AcquisitionError,
    SecurityPolicyViolationError,
    SnapshotIntegrityError,
    _check_path,
    _manifest_lock,
    _private_root,
    _read_records,
    _staged_bytes,
    _sync_directory,
    compute_snapshot_path,
)

EXTRACTOR_VERSION = "1.2.0"
_CURRENT_SCHEMA = "5.2.2-intermediate.2"
_PREVIOUS_SCHEMA = "5.2.2-intermediate.1"
EXTRACTION_FIDELITY_THRESHOLD = 0.95
MAX_EXTRACTION_BYTES = 50_000_000  # 50 MB
MAX_PDF_PAGES = 500
MAX_PDF_EXTRACTED_TEXT_BYTES = 20_000_000  # 20 MB guard against PDF decompression bombs
MAX_DOM_DEPTH = 128
MAX_DOM_NODES = 100_000
GAZETTE_712_SOURCE_BLOCKER = "PENDING_GAZETTE_712_ORIGINAL_2021_ACQUISITION"

VISIBLE_TEXT_RECONSTRUCTION_CONTRACT = (
    "Canonical DOM-order visible-text reconstruction: "
    "(1) stripped/chrome element removal preserves element.tail in DOM order; "
    "(2) inline elements (<em>, <span>, <strong>, <a>, etc.) preserve word continuity without injected spaces; "
    "(3) <br>/<hr> and block boundaries emit newlines without fusing adjacent words; "
    "(4) nested <ol>/<ul> subclauses are emitted in exact DOM order before any trailing proviso text; "
    "(5) sibling block elements under wrapper <div>/<section> containers remain distinct segments; "
    "(6) simple regular tables reconstruct cell rows with ' | ' and '\\n', while complex merged/nested tables "
    "and unsupported substantive structures are explicitly quarantined rather than silently discarded."
)

STATUTORY_IDENTIFIER_GRAMMAR = (
    "Shared HTML/PDF statutory identifier grammar: "
    "base positive integer [1..9999] across ASCII (0-9), Arabic-Indic (\u0660-\u0669), "
    "and Extended Arabic-Indic (\u06f0-\u06f9) digits; optional statutory suffix "
    "('مكرر'/'مكرراً' with optional sub-marker, or 'bis'/'ter'/'quater'); "
    "optional clause/subclause qualifiers e.g. '(2)' or '(2)(a)'. "
    "Ordered lists honor <ol start=...> and <li value=...>. Unsupported identifiers are quarantined/rejected."
)

_ARTICLE_CONTAINERS_SELECTOR = ("section", "article", "div")
_ARTICLE_WRAPPERS = frozenset({"div", "section", "main", "header", "blockquote"})
_LIST_WRAPPERS = frozenset({"div", "section", "blockquote"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4"})
_ARTICLE_HEADING_TAGS = _HEADING_TAGS - {"h1"}
_STRIP_TAGS = frozenset(
    {"script", "style", "noscript", "template", "iframe", "svg", "object", "embed"}
)
_CHROME_TAGS = frozenset({"nav", "footer", "aside"})
_CHROME_MARKERS_RE = re.compile(
    r"(?:^|[\s_-])(?:cookie|banner|breadcrumb|sidebar|nav|navbar|menu|toolbar|social|share|pagination|modal|skip-link)(?:$|[\s_-])",
    re.I,
)
_CHALLENGE_HTML_RE = re.compile(
    rb"cf-chl-|/cdn-cgi/challenge-platform/|<title>\s*(?:just a moment|access denied|attention required)",
    re.I,
)

_BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "section",
        "article",
        "ol",
        "ul",
        "li",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "blockquote",
        "pre",
        "dl",
        "dt",
        "dd",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "main",
        "address",
    }
)
_UNSUPPORTED_SUBSTANTIVE_TAGS = frozenset(
    {"form", "fieldset", "figure", "figcaption", "details", "summary", "dialog", "canvas", "math"}
)
_INLINE_PASS_TAGS = frozenset(
    {
        "em",
        "strong",
        "b",
        "i",
        "u",
        "s",
        "span",
        "a",
        "small",
        "big",
        "sub",
        "sup",
        "mark",
        "abbr",
        "cite",
        "code",
        "kbd",
        "samp",
        "var",
        "q",
        "dfn",
        "time",
        "bdi",
        "bdo",
        "label",
        "font",
        "ins",
        "del",
        "ruby",
        "rt",
        "rp",
        "data",
        "wbr",
    }
)

_ARABIC_DIGITS_TRANS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_DIGIT_CHARS = r"0-9\u0660-\u0669\u06f0-\u06f9"


# Use the same tokens for standalone attributes and article headings.
def _identifier_pattern(digits: str) -> str:
    base = rf"[{digits}]{{1,4}}"
    number = rf"[{digits}]{{1,3}}"
    marker = rf"(?:{number}|[أ-يa-zA-Z])"
    suffix = rf"(?:مكرر(?:اً)?(?:\s+(?:{marker}|\(\s*{number}\s*\)))?|bis|ter|quater)"
    return (
        rf"(?P<base>\(\s*{base}\s*\)|{base})"
        rf"(?:\s*(?P<suffix_pre>{suffix}))?"
        rf"(?P<qualifiers>(?:\s*\(\s*{marker}\s*\)){{0,2}})"
        rf"(?:\s*(?P<suffix_post>{suffix}))?"
    )


_ARTICLE_ID_TOKEN_RE = re.compile(_identifier_pattern("0-9"), re.I)
_HEADING_IDENTIFIER = _identifier_pattern(_DIGIT_CHARS)
_EXPLICIT_CLAUSE_RE = re.compile(r"([0-9]{1,4}|[أ-يa-zA-Z])")

# Heading with explicit keyword: المادة / مادة / Article
_ARTICLE_HEADING_PREFIX_RE = re.compile(
    r"^\s*(?:المادة|مادة|Article)\b\s*(.*)$",
    re.I | re.S,
)
_HEADING_BODY_WITH_SEP_RE = re.compile(
    rf"^(?P<ident>{_HEADING_IDENTIFIER})(?:\s*(?P<sep>[—\-:–])\s*(?P<rest>.*?))?\s*$",
    re.I | re.S,
)
_HEADING_BODY_UNSEPARATED_RE = re.compile(
    rf"^(?P<ident>{_HEADING_IDENTIFIER})(?:\s+(?P<rest>.+))?\s*$",
    re.I | re.S,
)
_AMBIGUOUS_ARTICLE_HEADING_RE = re.compile(
    r"^\s*(?:المادة|مادة|Article)\b\s*(?:$|\([^)]*\)|[^\s:]+(?:\s*[:—\-–]|$))",
    re.I,
)

_LEADING_CLAUSE_PREFIX_RE = re.compile(
    rf"^\s*(?:\(\s*([{_DIGIT_CHARS}]+|[أ-يa-zA-Z])\s*\)|([{_DIGIT_CHARS}]+|[أ-يa-zA-Z])[.\-)])(?:\s+(.+)|\s*)$",
    re.S,
)


class ExtractionError(AcquisitionError):
    """Raised when extraction input is malformed, truncated, or unsafe to parse."""


class ExtractionDiagnostic(BaseModel):
    """Structured diagnostic event separating direct observation from heuristic suspicion."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=1)
    severity: Literal["warning", "error", "quarantine"]
    detection_basis: Literal["direct_observation", "heuristic_suspicion", "structural_check"]
    message: str = Field(min_length=1)
    page_number: int | None = Field(default=None, ge=1)
    source_locator: str | None = None


class ExtractedClause(BaseModel):
    """Deterministic clause/subclause extracted within a statutory article."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    clause_number: str | None = None
    subclause_number: str | None = None
    text: str = Field(min_length=1)
    normalized_text: str
    source_locator: str = Field(min_length=1)
    page_number: int | None = Field(default=None, ge=1)


class ExtractedArticle(BaseModel):
    """Article-level intermediate extraction record (pre-versioning / pre-publication)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    article_number: str = Field(min_length=1)
    article_title: str | None = None
    text: str
    normalized_text: str
    clauses: tuple[ExtractedClause, ...] = ()
    source_locator: str = Field(min_length=1)
    page_start: int | None = Field(default=None, ge=1)
    page_end: int | None = Field(default=None, ge=1)
    extraction_method: Literal["html_dom", "pdf_text", "ocr"]
    cmap_corruption_detected: bool = False
    cmap_suspicion_detected: bool = False
    extraction_fidelity_score: float | None = Field(default=None, ge=0.0, le=1.0)
    human_verification_status: Literal["unreviewed"] = "unreviewed"
    review_required: bool = False
    review_reasons: tuple[str, ...] = ()
    publication_eligibility: Literal["UNREVIEWED_STAGED", "QUARANTINED_REVIEW_REQUIRED"] = (
        "UNREVIEWED_STAGED"
    )


class PageExtraction(BaseModel):
    """Per-page PDF extraction boundary and diagnostics."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    page_number: int = Field(ge=1)
    raw_text: str
    char_count: int = Field(ge=0)
    image_count: int = Field(ge=0)
    drawing_count: int = Field(ge=0)
    reading_order_ambiguous: bool = False
    cmap_corruption_detected: bool = False
    cmap_suspicion_detected: bool = False
    ocr_required: bool = False
    diagnostics: tuple[ExtractionDiagnostic, ...] = ()


class ReviewQueueItem(BaseModel):
    """Deterministic human-review quarantine record for RV-03 / S-06."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    review_id: str = Field(min_length=1)
    document_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    snapshot_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    page_number: int | None = Field(default=None, ge=1)
    segment_id: str | None = None
    diagnostic_codes: tuple[str, ...] = Field(min_length=1)
    diagnostic_summary: str = Field(min_length=1)
    extraction_method: Literal["html_dom", "pdf_text", "ocr"]
    review_status: Literal["pending_human_review"] = "pending_human_review"
    source_locator: str = Field(min_length=1)
    quarantined_publication_state: Literal["BLOCKED_LEGAL_TOPIC"] = "BLOCKED_LEGAL_TOPIC"


class HistoricalSourceEvidence(BaseModel):
    """Caller-supplied Gazette 712 provenance claim bound to exact bytes for review."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str = Field(min_length=1)
    document_id: str = Field(min_length=1)
    snapshot_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    gazette_number: Literal["712"] = "712"
    gazette_date: Literal["2021-09-26"] = "2021-09-26"
    attestation_id: str = Field(min_length=1)
    authenticity_tier: AuthenticityTier
    evidence_ref: str = Field(min_length=1)
    accepted: Literal[True] = True

    @field_validator("authenticity_tier")
    @classmethod
    def _reject_legacy_unattested(cls, tier: AuthenticityTier) -> AuthenticityTier:
        if tier is AuthenticityTier.LEGACY_UNATTESTED:
            raise ValueError("HistoricalSourceEvidence cannot use LEGACY_UNATTESTED tier")
        return tier


class ExtractionBundle(BaseModel):
    """Deterministic intermediate extraction artifact stored in private staging.

    Note: `canonical_output_sha256` establishes byte-level content integrity of the serialized
    extraction output only; it does not establish source authenticity.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = _CURRENT_SCHEMA
    document_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    snapshot_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    language: Literal["ar", "en"]
    is_authoritative: bool
    authenticity_tier: AuthenticityTier
    redistribution_clearance: RedistributionClearance
    artifact_type: Literal["raw_html", "raw_pdf"]
    extraction_method: Literal["html_dom", "pdf_text", "ocr"]
    source_role: SourceRole
    # These legacy fields declare the staging partition. Verification is a separate state.
    is_historical_unamended_source: bool = False
    historical_source_edition: str | None = None
    requested_historical_edition: str | None = None
    verified_historical_lineage: bool = False
    historical_provenance_status: Literal[
        "not_applicable",
        "unverified_claimed_edition",
        "verified_attested_historical",
        "synthetic_test_only",
    ] = "not_applicable"
    historical_evidence_source_id: str | None = None
    historical_evidence_snapshot_sha256: str | None = None
    is_synthetic_fixture: bool = False
    title: str | None = None
    headings: tuple[str, ...] = ()
    articles: tuple[ExtractedArticle, ...] = ()
    pages: tuple[PageExtraction, ...] = ()
    diagnostics: tuple[ExtractionDiagnostic, ...] = ()
    review_queue: tuple[ReviewQueueItem, ...] = ()
    cmap_corruption_detected: bool = False
    cmap_suspicion_detected: bool = False
    ocr_required: bool = False
    requires_human_review: bool = False
    extraction_fidelity_score_summary: float | None = Field(default=None, ge=0.0, le=1.0)
    canonical_output_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")


class HistoricalBlockerRecord(BaseModel):
    """Explicit unresolved blocker record for Gazette No. 712 archival acquisition."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    blocker_code: str = GAZETTE_712_SOURCE_BLOCKER
    instrument_id: str = "FDL_33_2021"
    affected_articles: tuple[str, ...] = ("8(3)", "54", "60")
    target_gazette: str = "Official Gazette No. 712 (Supplement) dated 2021-09-26"
    acquired: bool = False
    derived_from_consolidated_forbidden: bool = True
    reason: str = (
        "Original 2021 unamended text of Articles 8(3), 54, and 60 from Gazette 712 has not been "
        "independently acquired and cannot be reverse-derived from consolidated portal text."
    )


def report_gazette_712_blocker(staging_root: Path | None = None) -> HistoricalBlockerRecord:
    """Report the pending acquisition. M5.2.2 stages claims without accepting Gazette evidence."""
    if staging_root is not None:
        _private_root(staging_root)
    return HistoricalBlockerRecord()


def get_toolchain_metadata() -> dict[str, str]:
    """Return operational dependency versions separate from deterministic canonical hashes."""
    import lxml
    import pymupdf

    return {
        "extractor_version": EXTRACTOR_VERSION,
        "normalizer_version": ARABIC_NORMALIZER_VERSION,
        "lxml_version": str(getattr(lxml, "__version__", "unknown")),
        "pymupdf_version": str(getattr(pymupdf, "__version__", "unknown")),
    }


def _compute_bundle_canonical_hash(payload: dict[str, Any]) -> str:
    canonical = dict(payload)
    canonical.pop("canonical_output_sha256", None)
    serialized = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _finalize_bundle(bundle_dict: dict[str, Any]) -> ExtractionBundle:
    candidate_data = dict(bundle_dict)
    candidate_data["canonical_output_sha256"] = "0" * 64
    validated = ExtractionBundle(**candidate_data)
    digest = _compute_bundle_canonical_hash(validated.model_dump(mode="json"))
    finalized = validated.model_copy(update={"canonical_output_sha256": digest})
    return verify_extraction_bundle(finalized)


def _deterministic_review_id(
    source_id: str,
    snapshot_sha256: str,
    codes: tuple[str, ...],
    locator: str,
    page_number: int | None,
    segment_id: str | None = None,
) -> str:
    seed = json.dumps((source_id, snapshot_sha256, sorted(codes), locator, page_number, segment_id))
    return "rev-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _validate_fidelity_score(score: float | None) -> float | None:
    """Validate optional extraction fidelity score consistently across HTML and PDF."""
    if score is None:
        return None
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise ValueError(
            f"measured_fidelity_score must be a finite float in [0.0, 1.0], got {score!r}"
        )
    numeric = float(score)
    if not math.isfinite(numeric) or not (0.0 <= numeric <= 1.0):
        raise ValueError(
            f"measured_fidelity_score must be a finite float in [0.0, 1.0], got {score!r}"
        )
    return numeric


def parse_article_identifier(raw: str | None) -> str | None:
    """Parse and canonicalize a statutory article identifier under the shared grammar.

    Supports ASCII (0-9), Arabic-Indic (٠-٩), and Extended Arabic-Indic (۰-۹) digits,
    clause qualifiers such as `51(2)`, and suffixes (`مكرر`, `bis`, `ter`, `quater`).
    Rejects non-statutory strings (e.g. `terms`, `0`, empty) by returning None.
    """
    if raw is None:
        return None
    translated = re.sub(r"\s+", " ", raw.translate(_ARABIC_DIGITS_TRANS)).strip()
    if not translated:
        return None
    m = _ARTICLE_ID_TOKEN_RE.fullmatch(translated)
    if not m:
        return None
    base_num_int = int(m["base"].strip("() "))
    if base_num_int <= 0:
        return None
    parts = [str(base_num_int)]
    suffix_pre = m["suffix_pre"]
    qualifiers = m["qualifiers"]
    suffix_post = m["suffix_post"]
    if suffix_pre and suffix_post:
        return None

    def _norm_suffix(suf: str) -> str:
        s = re.sub(r"\s+", " ", suf).strip()
        if s.lower() in {"bis", "ter", "quater"}:
            return s.lower()
        return s

    if suffix_pre:
        parts.append(f" {_norm_suffix(suffix_pre)}")
    if qualifiers:
        cleaned_quals = re.sub(r"\s*\(\s*([^)]+?)\s*\)\s*", r"(\1)", qualifiers).strip()
        parts.append(cleaned_quals)
    if suffix_post:
        parts.append(f" {_norm_suffix(suffix_post)}")
    return "".join(parts)


def _parse_article_heading(
    heading_text: str, *, allow_unseparated_title: bool = False
) -> tuple[Literal["valid", "invalid_article", "non_article"], str | None, str | None, str | None]:
    """Classify a heading line as valid article, ambiguous/invalid article, or non-article.

    Returns `(status, article_number, separator, trailing_text)`.
    """
    cleaned = _clean_dom_text(heading_text)
    if not cleaned:
        return "non_article", None, None, None
    m_prefix = _ARTICLE_HEADING_PREFIX_RE.match(cleaned)
    if not m_prefix:
        return "non_article", None, None, None
    remainder = m_prefix.group(1).strip()
    if not remainder:
        return "invalid_article", None, None, None

    m_body = _HEADING_BODY_WITH_SEP_RE.match(remainder)
    if m_body:
        ident = parse_article_identifier(m_body.group("ident"))
        if ident is not None:
            sep = m_body.groupdict().get("sep")
            rest = m_body.group("rest")
            trailing = _clean_dom_text(rest) if rest else None
            return "valid", ident, sep, trailing or None

    if allow_unseparated_title:
        m_unsep = _HEADING_BODY_UNSEPARATED_RE.match(remainder)
        if m_unsep:
            ident = parse_article_identifier(m_unsep.group("ident"))
            if ident is not None:
                rest = m_unsep.group("rest")
                trailing = _clean_dom_text(rest) if rest else None
                return "valid", ident, None, trailing or None

    if allow_unseparated_title or _AMBIGUOUS_ARTICLE_HEADING_RE.match(cleaned):
        return "invalid_article", None, None, None
    return "non_article", None, None, None


def _parse_int_attr(raw: str | None) -> int | None:
    if raw is None:
        return None
    translated = raw.translate(_ARABIC_DIGITS_TRANS).strip()
    if not re.fullmatch(r"[+-]?[0-9]{1,9}", translated):
        return None
    return int(translated)


def _parse_explicit_clause(raw: str) -> str | None:
    marker = raw.translate(_ARABIC_DIGITS_TRANS).strip()
    if marker.startswith("(") and marker.endswith(")"):
        marker = marker[1:-1].strip()
    if not _EXPLICIT_CLAUSE_RE.fullmatch(marker):
        return None
    if marker.isascii() and marker.isdigit():
        num = int(marker)
        return str(num) if num > 0 else None
    return marker


def _parse_clause_marker(text: str) -> str | None:
    match = _LEADING_CLAUSE_PREFIX_RE.match(text)
    return _parse_explicit_clause(match[1] or match[2]) if match else None


def _clean_dom_text(raw: str) -> str:
    """Reconstruct normalized readable text from decoded DOM text nodes.

    Explicit reconstruction contract:
    - Converts HTML `&nbsp;` (`\\u00a0`) and inline space/tab runs into single spaces.
    - Normalizes line endings (`\\r\\n`/`\\r` -> `\\n`).
    - Preserves Arabic diacritics, punctuation, digits, and exact wording verbatim
      (never performs search normalization here); result is DOM reconstruction, NOT raw HTML bytes.
    """
    text = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    lines = [
        re.sub(r"[ \t\u2000-\u200a\u202f\u205f\u3000]+", " ", ln).strip() for ln in text.split("\n")
    ]
    return "\n".join(ln for ln in lines if ln).strip()


def _validate_synthetic_boundary(source_id: str, document_id: str, allow_synthetic: bool) -> bool:
    is_synthetic = any(
        val.upper().startswith("SYNTHETIC_TEST_ONLY") for val in (source_id, document_id)
    )
    if is_synthetic and not allow_synthetic:
        raise SecurityPolicyViolationError(
            "Synthetic test fixtures cannot be extracted without explicit allow_synthetic=True"
        )
    return is_synthetic


def _resolve_historical_classification(
    *,
    historical_edition: str | None,
    historical_evidence: HistoricalSourceEvidence | None,
    source_id: str,
    document_id: str,
    snapshot_sha256: str,
    is_synthetic: bool,
) -> tuple[
    bool,
    bool,
    Literal[
        "not_applicable",
        "unverified_claimed_edition",
        "verified_attested_historical",
        "synthetic_test_only",
    ],
    str | None,
    str | None,
    list[ExtractionDiagnostic],
]:
    """Separate caller-requested edition classification from verified historical provenance."""
    diagnostics: list[ExtractionDiagnostic] = []
    evidence = None
    if historical_evidence is not None:
        evidence = HistoricalSourceEvidence.model_validate(historical_evidence.model_dump())
        if is_synthetic:
            raise SecurityPolicyViolationError(
                "Synthetic fixtures cannot carry official HistoricalSourceEvidence"
            )
        if historical_edition != "gazette_712_2021_original":
            raise SecurityPolicyViolationError(
                "HistoricalSourceEvidence requires historical_edition='gazette_712_2021_original'"
            )
        if (
            evidence.source_id != source_id
            or evidence.document_id != document_id
            or evidence.snapshot_sha256.lower() != snapshot_sha256.lower()
        ):
            raise SnapshotIntegrityError(
                "HistoricalSourceEvidence does not match exact source_id, document_id, and snapshot_sha256"
            )

    if historical_edition != "gazette_712_2021_original":
        return False, False, "not_applicable", None, None, diagnostics

    if is_synthetic:
        return True, False, "synthetic_test_only", None, None, diagnostics

    diagnostics.append(
        ExtractionDiagnostic(
            code="UNVERIFIED_HISTORICAL_LINEAGE",
            severity="quarantine",
            detection_basis="structural_check",
            message=(
                "Gazette 712 lineage is unresolved until independently accepted edition evidence "
                "is bound to the snapshot through the provenance workflow."
            ),
            source_locator="document:historical_provenance",
        )
    )
    return (
        True,
        False,
        "unverified_claimed_edition",
        evidence.source_id if evidence else None,
        evidence.snapshot_sha256.lower() if evidence else None,
        diagnostics,
    )


def _read_snapshot_single_open(path: Path, *, expected_sha256: str, max_bytes: int) -> bytes:
    """Open target snapshot once, enforce size & regular-file checks, and verify exact SHA-256."""
    _check_path(path)
    try:
        with path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ExtractionError(f"Snapshot is not a regular file: {path}")
            if info.st_size > max_bytes:
                raise ExtractionError(
                    f"Snapshot exceeds maximum extraction limit of {max_bytes} bytes"
                )
            content = handle.read(max_bytes + 1)
    except OSError as exc:
        raise ExtractionError(f"Could not read snapshot file {path}: {exc}") from exc

    if len(content) > max_bytes:
        raise ExtractionError(f"Snapshot exceeds maximum extraction limit of {max_bytes} bytes")

    actual = hashlib.sha256(content).hexdigest().lower()
    if actual != expected_sha256.lower():
        raise SnapshotIntegrityError(
            f"Snapshot SHA-256 checksum mismatch: expected {expected_sha256}, computed {actual}"
        )
    return content


def _enforce_dom_limits(root: Any, *, max_depth: int, max_nodes: int) -> None:
    """Iterative DOM tree walk verifying depth and total node count without recursion."""
    stack: list[tuple[Any, int]] = [(root, 1)]
    node_count = 0
    while stack:
        node, depth = stack.pop()
        node_count += 1
        if node_count > max_nodes:
            raise ExtractionError(f"HTML DOM exceeds maximum node count limit ({max_nodes})")
        if depth > max_depth:
            raise ExtractionError(f"HTML DOM exceeds maximum nesting depth limit ({max_depth})")
        for child in node:
            stack.append((child, depth + 1))


def _is_chrome_element(elem: Any) -> bool:
    tag = elem.tag if isinstance(elem.tag, str) else ""
    if tag.lower() in _CHROME_TAGS:
        return True
    role = (elem.get("role") or "").strip().lower()
    if role in {"navigation", "banner", "contentinfo", "complementary", "dialog"}:
        return True
    cls_and_id = f"{elem.get('class') or ''} {elem.get('id') or ''}"
    # Never treat explicit law-article containers as chrome
    if "law-article" in cls_and_id or elem.get("data-article") is not None:
        return False
    return bool(_CHROME_MARKERS_RE.search(cls_and_id))


def _remove_preserving_tail(parent: Any, child: Any, prev_sibling: Any | None) -> None:
    """Remove an element while preserving its `.tail` text in exact DOM order."""
    tail = child.tail
    if tail:
        if prev_sibling is not None:
            prev_sibling.tail = (prev_sibling.tail or "") + tail
        else:
            parent.text = (parent.text or "") + tail
    parent.remove(child)


def _strip_chrome_iteratively(root: Any) -> None:
    """Remove scripts, styles, navigation, cookie banners, and portal chrome without losing tails."""
    stack: list[Any] = [root]
    while stack:
        parent = stack.pop()
        children = list(parent)
        prev_kept: Any | None = None
        for child in children:
            tag = child.tag.lower() if isinstance(child.tag, str) else ""
            if not tag or tag in _STRIP_TAGS or _is_chrome_element(child):
                _remove_preserving_tail(parent, child, prev_kept)
            else:
                prev_kept = child
                stack.append(child)


def _collect_inline_text(elem: Any) -> str:
    """Reconstruct visible text inside an element in DOM order without fusing across <br>/blocks."""
    parts: list[str] = []

    def _walk(node: Any) -> None:
        if not isinstance(node.tag, str):
            return
        tag = node.tag.lower()
        if tag in {"br", "hr"}:
            parts.append("\n")
            return
        is_block = tag in _BLOCK_TAGS and node is not elem
        if is_block:
            parts.append("\n")
        if node.text:
            parts.append(node.text)
        for ch in node:
            _walk(ch)
            if ch.tail:
                parts.append(ch.tail)
        if is_block:
            parts.append("\n")

    _walk(elem)
    return _clean_dom_text("".join(parts))


def _is_explicit_article_container(elem: Any) -> bool:
    tag = elem.tag.lower() if isinstance(elem.tag, str) else ""
    cls_tokens = (elem.get("class") or "").split()
    return (
        elem.get("data-article") is not None
        or "law-article" in cls_tokens
        or "article-block" in cls_tokens
        or tag == "article"
    )


def _extract_table(
    table_elem: Any, table_locator: str
) -> tuple[list[ExtractedClause], list[ExtractionDiagnostic], list[str]]:
    """Extract supported <table> structures faithfully; quarantine complex merged/nested tables."""
    diagnostics: list[ExtractionDiagnostic] = []
    clauses: list[ExtractedClause] = []
    body_parts: list[str] = []

    has_nested_table = any(
        isinstance(desc.tag, str) and desc.tag.lower() == "table" and desc is not table_elem
        for desc in table_elem.iter()
    )
    has_spans = False
    row_texts: list[str] = []

    # Collect caption and direct rows from table or thead/tbody/tfoot in DOM order (skipping nested tables)
    table_parts: list[Any] = []
    unresolved = bool((table_elem.text or "").strip())
    for child in table_elem:
        ctag = child.tag.lower()
        if ctag in {"caption", "tr"}:
            table_parts.append(child)
        elif ctag in {"thead", "tbody", "tfoot"}:
            table_parts.extend(sub for sub in child if sub.tag.lower() == "tr")
            unresolved |= bool((child.text or "").strip()) or any(
                (sub.tail or "").strip() or (sub.tag.lower() != "tr" and _collect_inline_text(sub))
                for sub in child
            )
        else:
            unresolved |= bool(_collect_inline_text(child))
        unresolved |= bool((child.tail or "").strip())

    for tr in table_parts:
        if tr.tag.lower() == "caption":
            caption = _collect_inline_text(tr)
            if caption:
                row_texts.append(caption)
            continue
        unresolved |= bool((tr.text or "").strip())
        cells: list[str] = []
        for cell in tr:
            cell_tag = cell.tag.lower() if isinstance(cell.tag, str) else ""
            unresolved |= bool((cell.tail or "").strip())
            if cell_tag not in {"th", "td"}:
                unresolved |= bool(_collect_inline_text(cell))
                continue
            has_spans |= any(
                attr in cell.attrib and _parse_int_attr(cell.get(attr)) != 1
                for attr in ("colspan", "rowspan")
            )
            cells.append(_collect_inline_text(cell))
        if any(cells):
            row_texts.append(" | ".join(cells))

    if has_nested_table or has_spans or unresolved:
        diagnostics.append(
            ExtractionDiagnostic(
                code="UNSUPPORTED_HTML_STRUCTURE",
                severity="quarantine",
                detection_basis="structural_check",
                message=(
                    "Complex HTML table with merged cells, nested tables, or unassigned text "
                    "requires human review."
                ),
                source_locator=table_locator,
            )
        )

    table_text = "\n".join(row_texts).strip()
    if not table_text:
        fallback = _collect_inline_text(table_elem)
        if fallback:
            table_text = fallback
            diagnostics.append(
                ExtractionDiagnostic(
                    code="UNSUPPORTED_HTML_STRUCTURE",
                    severity="quarantine",
                    detection_basis="structural_check",
                    message="Table content without standard row/cell structure requires human review.",
                    source_locator=table_locator,
                )
            )

    if table_text:
        clauses.append(
            ExtractedClause(
                clause_number=None,
                subclause_number=None,
                text=table_text,
                normalized_text=normalize_arabic_search(table_text),
                source_locator=table_locator,
            )
        )
        body_parts.append(table_text)

    return clauses, diagnostics, body_parts


def _extract_list_element(
    list_elem: Any,
    list_locator: str,
    *,
    parent_clause_num: str | None = None,
    depth: int = 1,
) -> tuple[list[ExtractedClause], list[ExtractionDiagnostic], list[str]]:
    """Extract <ol>/<ul> clauses in strict DOM order, honoring start/value and trailing provisos."""
    clauses: list[ExtractedClause] = []
    diagnostics: list[ExtractionDiagnostic] = []
    body_parts: list[str] = []

    list_tag = list_elem.tag.lower() if isinstance(list_elem.tag, str) else "ol"
    if list_tag == "ul":
        diagnostics.append(
            ExtractionDiagnostic(
                code="AMBIGUOUS_ARTICLE_STRUCTURE",
                severity="quarantine",
                detection_basis="structural_check",
                message=(
                    "Unordered <ul> clause list encountered; ordering ambiguity requires review."
                    if depth == 1
                    else "Unordered nested <ul> subclauses require review."
                ),
                source_locator=list_locator,
            )
        )

    next_num = 1
    if list_tag == "ol":
        start_attr = list_elem.get("start")
        if start_attr is not None:
            parsed_start = _parse_int_attr(start_attr)
            if parsed_start is None or parsed_start < 1:
                diagnostics.append(
                    ExtractionDiagnostic(
                        code="AMBIGUOUS_ARTICLE_STRUCTURE",
                        severity="quarantine",
                        detection_basis="structural_check",
                        message=f"Invalid <ol start={start_attr!r}> attribute requires review.",
                        source_locator=list_locator,
                    )
                )
            else:
                next_num = parsed_start
        if list_elem.get("reversed") is not None:
            diagnostics.append(
                ExtractionDiagnostic(
                    code="AMBIGUOUS_ARTICLE_STRUCTURE",
                    severity="quarantine",
                    detection_basis="structural_check",
                    message="Reversed <ol> numbering requires human review.",
                    source_locator=list_locator,
                )
            )

    li_items = [child for child in list_elem if child.tag.lower() == "li"]
    if (list_elem.text or "").strip() or any(
        (child.tail or "").strip() or (child.tag.lower() != "li" and _collect_inline_text(child))
        for child in list_elem
    ):
        diagnostics.append(
            ExtractionDiagnostic(
                code="UNSUPPORTED_HTML_STRUCTURE",
                severity="quarantine",
                detection_basis="structural_check",
                message="Substantive list content outside a supported list item requires review.",
                source_locator=list_locator,
            )
        )

    for idx, li in enumerate(li_items, start=1):
        li_locator = f"{list_locator}/li[{idx}]"
        if list_tag == "ol":
            val_attr = li.get("value")
            if val_attr is not None:
                parsed_val = _parse_int_attr(val_attr)
                if parsed_val is None or parsed_val < 1:
                    diagnostics.append(
                        ExtractionDiagnostic(
                            code="AMBIGUOUS_ARTICLE_STRUCTURE",
                            severity="quarantine",
                            detection_basis="structural_check",
                            message=f"Invalid <li value={val_attr!r}> attribute requires review.",
                            source_locator=li_locator,
                        )
                    )
                    current_num = next_num
                    next_num += 1
                else:
                    current_num = parsed_val
                    next_num = parsed_val + 1
            else:
                current_num = next_num
                next_num += 1
            default_num: str | None = str(current_num)
        else:
            default_num = None

        data_clause = li.get("data-clause") if depth == 1 else li.get("data-subclause")
        item_num = default_num
        if data_clause is not None:
            item_num = _parse_explicit_clause(data_clause)
            if item_num is None:
                diagnostics.append(
                    ExtractionDiagnostic(
                        code="INVALID_CLAUSE_IDENTIFIER",
                        severity="quarantine",
                        detection_basis="structural_check",
                        message=f"Invalid explicit clause identifier {data_clause!r}.",
                        source_locator=li_locator,
                    )
                )

        # Walk <li> children strictly in DOM order so trailing text after nested lists stays after subclauses
        inline_buf: list[str] = []
        if li.text:
            inline_buf.append(li.text)
        first_segment = True
        nested_count = 0
        block_count = 0
        table_count = 0

        def _apply_visible_marker(text: str) -> None:
            nonlocal first_segment, item_num
            if not first_segment:
                return
            first_segment = False
            marker = _parse_clause_marker(text)
            if marker is not None:
                if data_clause is None and (list_tag == "ul" or depth > 1):
                    item_num = marker
                elif marker != item_num:
                    diagnostics.append(
                        ExtractionDiagnostic(
                            code="INVALID_CLAUSE_IDENTIFIER",
                            severity="quarantine",
                            detection_basis="structural_check",
                            message=f"Visible clause marker {marker!r} conflicts with list identifier {item_num!r}.",
                            source_locator=li_locator,
                        )
                    )

        def _flush_inline_segment() -> None:
            seg = _clean_dom_text("".join(inline_buf))
            inline_buf.clear()
            if not seg:
                return
            _apply_visible_marker(seg)
            clauses.append(
                ExtractedClause(
                    clause_number=item_num if depth == 1 else parent_clause_num,
                    subclause_number=item_num if depth > 1 else None,
                    text=seg,
                    normalized_text=normalize_arabic_search(seg),
                    source_locator=li_locator,
                )
            )
            body_parts.append(seg)

        def _walk_list_child(child: Any, path: str) -> None:
            nonlocal nested_count, block_count, table_count
            ctag = child.tag.lower() if isinstance(child.tag, str) else ""
            if ctag in {"ol", "ul"}:
                _flush_inline_segment()
                nested_count += 1
                nested_loc = f"{path}/{ctag}[{nested_count}]"
                if depth >= 2:
                    diagnostics.append(
                        ExtractionDiagnostic(
                            code="AMBIGUOUS_ARTICLE_STRUCTURE",
                            severity="quarantine",
                            detection_basis="structural_check",
                            message="Deeply nested clause (>2 levels) requires human review.",
                            source_locator=nested_loc,
                        )
                    )
                sub_clauses, sub_diags, sub_parts = _extract_list_element(
                    child,
                    nested_loc,
                    parent_clause_num=item_num if depth == 1 else parent_clause_num,
                    depth=depth + 1,
                )
                clauses.extend(sub_clauses)
                diagnostics.extend(sub_diags)
                body_parts.extend(sub_parts)
            elif ctag in {"br", "hr"}:
                inline_buf.append("\n")
            elif ctag == "table":
                _flush_inline_segment()
                table_count += 1
                t_clauses, t_diags, t_parts = _extract_table(child, f"{path}/table[{table_count}]")
                clauses.extend(t_clauses)
                diagnostics.extend(t_diags)
                body_parts.extend(t_parts)
            elif ctag in _LIST_WRAPPERS:
                _flush_inline_segment()
                block_count += 1
                wrapper_path = f"{path}/{ctag}[{block_count}]"
                if child.text:
                    inline_buf.append(child.text)
                for nested_child in child:
                    _walk_list_child(nested_child, wrapper_path)
                _flush_inline_segment()
            elif ctag in _INLINE_PASS_TAGS or not ctag:
                inline_buf.append(_collect_inline_text_raw(child))
            else:
                _flush_inline_segment()
                block_count += 1
                sub_c, sub_d, sub_p = _extract_content_nodes(
                    [child], f"{path}/block[{block_count}]"
                )
                for clause in sub_c:
                    _apply_visible_marker(clause.text)
                    clauses.append(
                        clause.model_copy(
                            update={
                                "clause_number": item_num if depth == 1 else parent_clause_num,
                                "subclause_number": item_num if depth > 1 else None,
                            }
                        )
                    )
                diagnostics.extend(sub_d)
                body_parts.extend(sub_p)
            if child.tail:
                inline_buf.append(child.tail)

        for child in li:
            _walk_list_child(child, li_locator)
        _flush_inline_segment()

    return clauses, diagnostics, body_parts


def _collect_inline_text_raw(elem: Any) -> str:
    """Collect raw text/tail inside an inline node preserving <br> as newline without cleaning."""
    if not isinstance(elem.tag, str):
        return ""
    if elem.tag.lower() in {"br", "hr"}:
        return "\n"
    buf: list[str] = []
    if elem.text:
        buf.append(elem.text)
    for child in elem:
        buf.append(_collect_inline_text_raw(child))
        if child.tail:
            buf.append(child.tail)
    return "".join(buf)


def _node_contains_block_children(elem: Any) -> bool:
    for child in elem:
        ctag = child.tag.lower() if isinstance(child.tag, str) else ""
        if ctag in _BLOCK_TAGS or ctag in _UNSUPPORTED_SUBSTANTIVE_TAGS:
            return True
        if ctag in _INLINE_PASS_TAGS and _node_contains_block_children(child):
            return True
    return False


def _extract_content_nodes(
    items: list[Any | str],
    article_locator: str,
    *,
    skip_heading_elem: Any | None = None,
) -> tuple[list[ExtractedClause], list[ExtractionDiagnostic], list[str]]:
    """Extract clauses, tables, direct text, and block nodes strictly in DOM order."""
    clauses: list[ExtractedClause] = []
    diagnostics: list[ExtractionDiagnostic] = []
    body_parts: list[str] = []
    counters: dict[str, int] = {}

    def _next_loc(kind: str) -> str:
        counters[kind] = counters.get(kind, 0) + 1
        return f"{article_locator}/{kind}[{counters[kind]}]"

    def _emit_text_segment(raw_text: str, loc: str, explicit_clause: str | None = None) -> None:
        cleaned = _clean_dom_text(raw_text)
        if not cleaned:
            return
        marker = _parse_clause_marker(cleaned)
        clause_num = marker
        if explicit_clause is not None:
            clause_num = _parse_explicit_clause(explicit_clause)
            if clause_num is None or (marker is not None and marker != clause_num):
                diagnostics.append(
                    ExtractionDiagnostic(
                        code="INVALID_CLAUSE_IDENTIFIER",
                        severity="quarantine",
                        detection_basis="structural_check",
                        message=f"Explicit clause identifier {explicit_clause!r} is invalid or conflicts with visible text.",
                        source_locator=loc,
                    )
                )
        clauses.append(
            ExtractedClause(
                clause_number=clause_num,
                subclause_number=None,
                text=cleaned,
                normalized_text=normalize_arabic_search(cleaned),
                source_locator=loc,
            )
        )
        body_parts.append(cleaned)

    inline_buf: list[str] = []

    def _flush_inline(loc: str) -> None:
        if not inline_buf:
            return
        combined = "".join(inline_buf)
        inline_buf.clear()
        _emit_text_segment(combined, loc)

    def _walk_element(elem: Any) -> None:
        if elem is skip_heading_elem:
            return
        tag = elem.tag.lower() if isinstance(elem.tag, str) else ""
        if tag in _HEADING_TAGS:
            _flush_inline(_next_loc("text"))
            loc = _next_loc(tag)
            heading = _collect_inline_text(elem)
            status, _, _, _ = _parse_article_heading(heading, allow_unseparated_title=True)
            if status != "non_article":
                diagnostics.append(
                    ExtractionDiagnostic(
                        code="AMBIGUOUS_ARTICLE_STRUCTURE",
                        severity="quarantine",
                        detection_basis="structural_check",
                        message="Nested article heading found inside explicit article container.",
                        source_locator=loc,
                    )
                )
            _emit_text_segment(heading, loc)
            return

        if tag in {"ol", "ul"}:
            _flush_inline(_next_loc("text"))
            c_list, d_list, b_list = _extract_list_element(elem, _next_loc(tag))
            clauses.extend(c_list)
            diagnostics.extend(d_list)
            body_parts.extend(b_list)
            return

        if tag == "table":
            _flush_inline(_next_loc("text"))
            c_tbl, d_tbl, b_tbl = _extract_table(elem, _next_loc("table"))
            clauses.extend(c_tbl)
            diagnostics.extend(d_tbl)
            body_parts.extend(b_tbl)
            return

        if tag in _UNSUPPORTED_SUBSTANTIVE_TAGS:
            _flush_inline(_next_loc("text"))
            loc = _next_loc(tag)
            txt = _collect_inline_text(elem)
            if txt:
                diagnostics.append(
                    ExtractionDiagnostic(
                        code="UNSUPPORTED_HTML_STRUCTURE",
                        severity="quarantine",
                        detection_basis="structural_check",
                        message=f"Unsupported substantive HTML element <{tag}> requires human review.",
                        source_locator=loc,
                    )
                )
                _emit_text_segment(txt, loc)
            return

        if tag in {"br", "hr"}:
            inline_buf.append("\n")
            return

        if tag in _BLOCK_TAGS:
            _flush_inline(_next_loc("text"))
            if _node_contains_block_children(elem):
                sub_items: list[Any | str] = []
                if elem.text:
                    sub_items.append(elem.text)
                for ch in elem:
                    sub_items.append(ch)
                    if ch.tail:
                        sub_items.append(ch.tail)
                c_sub, d_sub, b_sub = _extract_content_nodes(sub_items, _next_loc(tag))
                clauses.extend(c_sub)
                diagnostics.extend(d_sub)
                body_parts.extend(b_sub)
            else:
                txt = _collect_inline_text(elem)
                _emit_text_segment(txt, _next_loc(tag), elem.get("data-clause"))
            return

        if tag in _INLINE_PASS_TAGS or not tag:
            inline_buf.append(_collect_inline_text_raw(elem))
            return

        # Unknown tag with substantive content: extract text conservatively and quarantine
        _flush_inline(_next_loc("text"))
        loc = _next_loc(tag)
        txt = _collect_inline_text(elem)
        if txt:
            diagnostics.append(
                ExtractionDiagnostic(
                    code="UNSUPPORTED_HTML_STRUCTURE",
                    severity="quarantine",
                    detection_basis="structural_check",
                    message=f"Unrecognized HTML element <{tag}> with substantive text requires review.",
                    source_locator=loc,
                )
            )
            _emit_text_segment(txt, loc)

    for item in items:
        if isinstance(item, str):
            inline_buf.append(item)
        else:
            _walk_element(item)
    _flush_inline(_next_loc("text"))

    return clauses, diagnostics, body_parts


def _iter_primary_dom_events(
    root: Any, explicit_containers: set[Any]
) -> list[tuple[str, Any, str]]:
    """Flatten wrapper containers in DOM order without duplicating or skipping content."""
    events: list[tuple[str, Any, str]] = []
    counter = 0

    explicit_ancestors: set[Any] = set()
    for element in explicit_containers:
        for ancestor in element.iterancestors():
            if ancestor is root:
                break
            explicit_ancestors.add(ancestor)

    def _has_heading_descendant(node: Any) -> bool:
        return any(
            isinstance(child.tag, str)
            and (
                child.tag.lower() in _HEADING_TAGS
                or (child.tag.lower() in _ARTICLE_WRAPPERS and _has_heading_descendant(child))
            )
            for child in node
        )

    def _walk(container: Any, path_prefix: str) -> None:
        nonlocal counter
        text_buf: list[str] = []

        def _flush_text() -> None:
            nonlocal counter
            if not text_buf:
                return
            cleaned = _clean_dom_text("".join(text_buf))
            text_buf.clear()
            if cleaned:
                counter += 1
                events.append(("text", cleaned, f"{path_prefix}/text[{counter}]"))

        if container.text:
            text_buf.append(container.text)

        for idx, child in enumerate(container, start=1):
            ctag = child.tag.lower() if isinstance(child.tag, str) else ""
            loc = f"{path_prefix}/{ctag or 'node'}[{idx}]"
            if child in explicit_containers:
                _flush_text()
                events.append(("explicit", child, loc))
            elif ctag == "h1":
                _flush_text()
                events.append(("h1", child, loc))
            elif ctag in {"h2", "h3", "h4"}:
                _flush_text()
                events.append(("heading", child, loc))
            elif child in explicit_ancestors or (
                ctag in _ARTICLE_WRAPPERS and _has_heading_descendant(child)
            ):
                _flush_text()
                unfamiliar = ctag not in _ARTICLE_WRAPPERS
                if unfamiliar:
                    events.append(("unresolved_wrapper", child, loc))
                _walk(child, loc)
                if unfamiliar:
                    events.append(("end_wrapper", child, loc))
            elif ctag in {"br", "hr"}:
                text_buf.append("\n")
            elif ctag in _INLINE_PASS_TAGS:
                text_buf.append(_collect_inline_text_raw(child))
            else:
                _flush_text()
                events.append(("content", child, loc))

            if child.tail:
                text_buf.append(child.tail)

        _flush_text()

    _walk(root, "root")
    return events


def _build_articles_and_review_queue(
    raw_articles_data: list[dict[str, Any]],
    doc_diagnostics: list[ExtractionDiagnostic],
    *,
    source_id: str,
    document_id: str,
    snapshot_sha256: str,
    bundle_method: Literal["html_dom", "pdf_text", "ocr"],
    measured_fidelity_score: float | None,
    low_fidelity_diag: ExtractionDiagnostic | None,
    historical_diag: ExtractionDiagnostic | None,
    ocr_pages: frozenset[int] = frozenset(),
) -> tuple[list[ExtractedArticle], list[ExtractionDiagnostic], list[ReviewQueueItem]]:
    """Shared article-level validation (duplicates, out-of-order, empty) and review-queue builder.

    Guarantees every quarantine diagnostic (article-level, page-level, orphan, and document-level)
    maps deterministically to review records and article review/eligibility flags.
    """
    counts: dict[str, int] = {}
    for item in raw_articles_data:
        counts[item["article_number"]] = counts.get(item["article_number"], 0) + 1

    prev_base_int: int | None = None
    for item in raw_articles_data:
        m_int = re.match(r"^([0-9]+)", item["article_number"])
        if m_int:
            cur_int = int(m_int.group(1))
            if prev_base_int is not None and cur_int < prev_base_int:
                item["diags"].append(
                    ExtractionDiagnostic(
                        code="UNEXPECTED_ARTICLE_BOUNDARY",
                        severity="quarantine",
                        detection_basis="structural_check",
                        message=(
                            f"Out-of-order article sequence detected: Article '{item['article_number']}' "
                            f"follows Article '{prev_base_int}'."
                        ),
                        page_number=item.get("page_start"),
                        source_locator=item["source_locator"],
                    )
                )
            prev_base_int = cur_int

    all_diagnostics: list[ExtractionDiagnostic] = list(doc_diagnostics)
    articles: list[ExtractedArticle] = []
    review_queue: list[ReviewQueueItem] = []

    doc_wide_quarantine_diags = [d for d in (low_fidelity_diag, historical_diag) if d is not None]
    all_diagnostics.extend(doc_wide_quarantine_diags)

    for item in raw_articles_data:
        art_num = item["article_number"]
        item_diags: list[ExtractionDiagnostic] = list(item["diags"])
        if counts[art_num] > 1:
            item_diags.append(
                ExtractionDiagnostic(
                    code="DUPLICATE_ARTICLE_ID",
                    severity="quarantine",
                    detection_basis="structural_check",
                    message=f"Duplicate article identifier '{art_num}' detected; never merged silently.",
                    page_number=item.get("page_start"),
                    source_locator=item["source_locator"],
                )
            )

        all_diagnostics.extend(item_diags)

        article_specific_q = [d for d in item_diags if d.severity == "quarantine"]
        effective_q_diags = (
            article_specific_q + item.get("page_quarantine_diags", []) + doc_wide_quarantine_diags
        )
        art_method: Literal["html_dom", "pdf_text", "ocr"] = item.get(
            "extraction_method", bundle_method
        )
        needs_review = bool(effective_q_diags) or art_method == "ocr"
        reasons = tuple(sorted({d.code for d in effective_q_diags}))

        if article_specific_q:
            segment_id = f"article:{art_num}"
            grouped_art_q: dict[tuple[str, int | None], list[ExtractionDiagnostic]] = {}
            for d in article_specific_q:
                q_loc = d.source_locator or item["source_locator"]
                q_pg = d.page_number if d.page_number is not None else item.get("page_start")
                grouped_art_q.setdefault((q_loc, q_pg), []).append(d)
            for (q_loc, q_pg), q_group in grouped_art_q.items():
                art_codes = tuple(sorted({d.code for d in q_group}))
                review_queue.append(
                    ReviewQueueItem(
                        review_id=_deterministic_review_id(
                            source_id,
                            snapshot_sha256,
                            art_codes,
                            q_loc,
                            q_pg,
                            segment_id,
                        ),
                        document_id=document_id,
                        source_id=source_id,
                        snapshot_sha256=snapshot_sha256,
                        page_number=q_pg,
                        segment_id=segment_id,
                        diagnostic_codes=art_codes,
                        diagnostic_summary="; ".join(d.message for d in q_group),
                        extraction_method=art_method,
                        source_locator=q_loc,
                    )
                )

        articles.append(
            ExtractedArticle(
                article_number=art_num,
                article_title=item["article_title"],
                text=item["text"],
                normalized_text=normalize_arabic_search(item["text"]),
                clauses=item["clauses"],
                source_locator=item["source_locator"],
                page_start=item.get("page_start"),
                page_end=item.get("page_end"),
                extraction_method=art_method,
                cmap_corruption_detected=item.get("cmap_corruption_detected", False),
                cmap_suspicion_detected=item.get("cmap_suspicion_detected", False),
                extraction_fidelity_score=measured_fidelity_score,
                review_required=needs_review,
                review_reasons=reasons,
                publication_eligibility=(
                    "QUARANTINED_REVIEW_REQUIRED" if needs_review else "UNREVIEWED_STAGED"
                ),
            )
        )

    # Page diagnostics exist once at page scope. Article flags reference the affected pages.
    grouped_doc_diags: dict[tuple[str, int | None], list[ExtractionDiagnostic]] = {}
    for d in doc_diagnostics + doc_wide_quarantine_diags:
        if d.severity == "quarantine":
            key = (d.source_locator or f"{bundle_method}:document", d.page_number)
            grouped_doc_diags.setdefault(key, []).append(d)

    for (loc, pg_no), diag_group in grouped_doc_diags.items():
        codes = tuple(sorted({d.code for d in diag_group}))
        review_queue.append(
            ReviewQueueItem(
                review_id=_deterministic_review_id(source_id, snapshot_sha256, codes, loc, pg_no),
                document_id=document_id,
                source_id=source_id,
                snapshot_sha256=snapshot_sha256,
                page_number=pg_no,
                diagnostic_codes=codes,
                diagnostic_summary="; ".join(d.message for d in diag_group),
                extraction_method=(
                    ("ocr" if pg_no in ocr_pages else "pdf_text") if pg_no else bundle_method
                ),
                source_locator=loc,
            )
        )

    return articles, all_diagnostics, review_queue


def extract_html_bytes(
    content: bytes,
    *,
    source_id: str,
    document_id: str,
    language: Literal["ar", "en"],
    is_authoritative: bool,
    authenticity_tier: AuthenticityTier,
    redistribution_clearance: RedistributionClearance,
    source_role: SourceRole = "extraction_primary",
    historical_edition: str | None = None,
    historical_evidence: HistoricalSourceEvidence | None = None,
    measured_fidelity_score: float | None = None,
    allow_synthetic: bool = False,
    max_bytes: int = MAX_EXTRACTION_BYTES,
) -> ExtractionBundle:
    """Deterministically extract statutory structure from raw UTF-8 HTML snapshot bytes."""
    from lxml import etree

    is_synthetic = _validate_synthetic_boundary(source_id, document_id, allow_synthetic)
    if is_authoritative and language != "ar":
        raise ValueError("Authoritative sources must be Arabic ('ar')")
    validated_score = _validate_fidelity_score(measured_fidelity_score)
    if not content:
        raise ExtractionError("Empty HTML content")
    if len(content) > max_bytes:
        raise ExtractionError(f"HTML size exceeds maximum extraction limit of {max_bytes} bytes")
    if b"\x00" in content:
        raise ExtractionError("HTML content contains unexpected NUL bytes")
    if _CHALLENGE_HTML_RE.search(content):
        raise ExtractionError("HTML challenge or portal access error page cannot be extracted")

    snapshot_sha256 = hashlib.sha256(content).hexdigest().lower()
    (
        is_hist,
        verified_hist,
        hist_status,
        hist_src_id,
        hist_sha,
        hist_diags,
    ) = _resolve_historical_classification(
        historical_edition=historical_edition,
        historical_evidence=historical_evidence,
        source_id=source_id,
        document_id=document_id,
        snapshot_sha256=snapshot_sha256,
        is_synthetic=is_synthetic,
    )

    try:
        text_html = content.removeprefix(b"\xef\xbb\xbf").decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ExtractionError(f"HTML snapshot is not valid UTF-8: {exc}") from exc

    parser = etree.HTMLParser(no_network=True, collect_ids=False, huge_tree=False)
    try:
        root = etree.HTML(text_html, parser)
    except etree.LxmlError as exc:
        raise ExtractionError(f"Malformed HTML document: {exc}") from exc

    if root is None or root.tag != "html" or root.find("body") is None:
        raise ExtractionError("Malformed HTML document missing <html> or <body>")

    _enforce_dom_limits(root, max_depth=MAX_DOM_DEPTH, max_nodes=MAX_DOM_NODES)

    title_el = root.find(".//title")
    title = _collect_inline_text(title_el) if title_el is not None else None
    body = root.find("body")
    _strip_chrome_iteratively(body)

    # Locate primary statutory container
    primary_root = body.find(".//main")
    if primary_root is None:
        for candidate in body.iter(*_ARTICLE_CONTAINERS_SELECTOR):
            if candidate.get("id") == "legislation-content" or "legislation-body" in (
                candidate.get("class") or ""
            ):
                primary_root = candidate
                break
    if primary_root is None:
        primary_root = body

    headings = tuple(
        _collect_inline_text(h1) for h1 in primary_root.findall(".//h1") if _collect_inline_text(h1)
    )
    if not title and headings:
        title = headings[0]

    # Identify top-level explicit article containers and flag nested ownership ambiguity
    all_explicit: list[Any] = [
        elem
        for elem in primary_root.iter(*_ARTICLE_CONTAINERS_SELECTOR)
        if _is_explicit_article_container(elem)
    ]
    all_explicit_set = set(all_explicit)
    top_explicit_set: set[Any] = set()
    nested_explicit_parents: set[Any] = set()
    for elem in all_explicit:
        parent_cursor = elem.getparent()
        ancestor_explicit: Any | None = None
        while parent_cursor is not None and parent_cursor is not primary_root:
            if parent_cursor in all_explicit_set:
                ancestor_explicit = parent_cursor
            parent_cursor = parent_cursor.getparent()
        if ancestor_explicit is not None:
            nested_explicit_parents.add(ancestor_explicit)
        else:
            top_explicit_set.add(elem)

    doc_diagnostics: list[ExtractionDiagnostic] = list(hist_diags)
    raw_articles_data: list[dict[str, Any]] = []
    heading_counter = 0
    current_heading_group: dict[str, Any] | None = None
    in_invalid_heading_scope = False

    def _flush_heading_group() -> None:
        nonlocal current_heading_group
        if current_heading_group is None:
            return
        grp = current_heading_group
        current_heading_group = None
        clauses, art_diags, body_parts = _extract_content_nodes(grp["items"], grp["source_locator"])
        full_text = "\n".join(body_parts).strip()
        if not full_text:
            art_diags.append(
                ExtractionDiagnostic(
                    code="EMPTY_ARTICLE_BODY",
                    severity="quarantine",
                    detection_basis="structural_check",
                    message=f"Article '{grp['article_number']}' has an empty body.",
                    source_locator=grp["source_locator"],
                )
            )
        raw_articles_data.append(
            {
                "article_number": grp["article_number"],
                "article_title": grp["article_title"],
                "text": full_text,
                "clauses": tuple(clauses),
                "source_locator": grp["source_locator"],
                "diags": art_diags,
            }
        )

    def _extract_explicit_container(block: Any, dom_loc: str) -> None:
        locator = dom_loc
        art_diags: list[ExtractionDiagnostic] = []

        if block in nested_explicit_parents:
            art_diags.append(
                ExtractionDiagnostic(
                    code="AMBIGUOUS_ARTICLE_STRUCTURE",
                    severity="quarantine",
                    detection_basis="structural_check",
                    message="Nested explicit article containers detected; ambiguous article ownership requires review.",
                    source_locator=locator,
                )
            )

        raw_data_art = block.get("data-article")
        art_num: str | None = None
        if raw_data_art is not None:
            art_num = parse_article_identifier(raw_data_art)
            if art_num is None:
                art_diags.append(
                    ExtractionDiagnostic(
                        code="INVALID_ARTICLE_IDENTIFIER",
                        severity="quarantine",
                        detection_basis="structural_check",
                        message=f"Unsupported or invalid data-article identifier {raw_data_art!r}; cannot accept or invent identifier.",
                        source_locator=locator,
                    )
                )

        heading_el = next(
            (
                candidate
                for candidate in block
                if isinstance(candidate.tag, str)
                and candidate.tag.lower() in _ARTICLE_HEADING_TAGS
                and _ARTICLE_HEADING_PREFIX_RE.match(_collect_inline_text(candidate))
            ),
            None,
        )
        heading_text = _collect_inline_text(heading_el) if heading_el is not None else ""
        art_title: str | None = None
        if heading_text:
            h_status, parsed_num, _, trailing = _parse_article_heading(
                heading_text, allow_unseparated_title=True
            )
            if h_status == "valid" and parsed_num is not None:
                if art_num is None:
                    art_num = parsed_num
                elif art_num != parsed_num:
                    art_diags.append(
                        ExtractionDiagnostic(
                            code="AMBIGUOUS_ARTICLE_STRUCTURE",
                            severity="quarantine",
                            detection_basis="structural_check",
                            message=f"data-article '{art_num}' conflicts with heading '{parsed_num}'.",
                            source_locator=locator,
                        )
                    )
                art_title = trailing
            elif h_status == "invalid_article":
                art_diags.append(
                    ExtractionDiagnostic(
                        code="AMBIGUOUS_ARTICLE_STRUCTURE",
                        severity="quarantine",
                        detection_basis="structural_check",
                        message=f"Article container missing recognizable article number in heading '{heading_text}'.",
                        source_locator=locator,
                    )
                )

        if not art_num:
            # Never invent missing/invalid article numbers; preserve diagnostics on locator
            art_diags.append(
                ExtractionDiagnostic(
                    code="MISSING_ARTICLE_IDENTIFIER",
                    severity="quarantine",
                    detection_basis="structural_check",
                    message="Article block lacks verifiable article identifier; cannot invent number.",
                    source_locator=locator,
                )
            )
            for d in art_diags:
                doc_diagnostics.append(d.model_copy(update={"source_locator": locator}))
            return

        # Re-anchor any earlier container-level diagnostics to final article source_locator
        final_loc = f"{dom_loc}[article={art_num}]"
        art_diags = [d.model_copy(update={"source_locator": final_loc}) for d in art_diags]

        # A nested article has its own ownership. The unresolved boundary above covers its source.
        if block in nested_explicit_parents:
            for descendant in list(block.iterdescendants(*_ARTICLE_CONTAINERS_SELECTOR)):
                if descendant in all_explicit_set and block in descendant.iterancestors():
                    _remove_preserving_tail(
                        descendant.getparent(), descendant, descendant.getprevious()
                    )

        # Every visible segment becomes ordered content, heading metadata or a locator for review.
        block_items: list[Any | str] = []
        if block.text:
            block_items.append(block.text)
        for ch in block:
            block_items.append(ch)
            if ch.tail:
                block_items.append(ch.tail)

        clauses, body_diags, body_parts = _extract_content_nodes(
            block_items, final_loc, skip_heading_elem=heading_el
        )
        art_diags.extend(body_diags)
        full_text = "\n".join(body_parts).strip()
        if not full_text:
            art_diags.append(
                ExtractionDiagnostic(
                    code="EMPTY_ARTICLE_BODY",
                    severity="quarantine",
                    detection_basis="structural_check",
                    message=f"Article '{art_num}' has an empty body.",
                    source_locator=final_loc,
                )
            )

        raw_articles_data.append(
            {
                "article_number": art_num,
                "article_title": art_title,
                "text": full_text,
                "clauses": tuple(clauses),
                "source_locator": final_loc,
                "diags": art_diags,
            }
        )

    dom_events = _iter_primary_dom_events(primary_root, top_explicit_set)
    for kind, payload, loc in dom_events:
        if kind == "explicit":
            _flush_heading_group()
            in_invalid_heading_scope = False
            _extract_explicit_container(payload, loc)
        elif kind in {"h1", "end_wrapper", "unresolved_wrapper"}:
            _flush_heading_group()
            in_invalid_heading_scope = False
            if kind == "unresolved_wrapper":
                doc_diagnostics.append(
                    ExtractionDiagnostic(
                        code="UNSUPPORTED_HTML_STRUCTURE",
                        severity="quarantine",
                        detection_basis="structural_check",
                        message="Explicit article found inside an unsupported wrapper. Review surrounding ownership.",
                        source_locator=loc,
                    )
                )
        elif kind == "heading":
            heading_text = _collect_inline_text(payload)
            h_status, parsed_num, _, trailing = _parse_article_heading(
                heading_text, allow_unseparated_title=True
            )
            if h_status == "valid" and parsed_num is not None:
                _flush_heading_group()
                in_invalid_heading_scope = False
                heading_counter += 1
                htag = payload.tag.lower() if isinstance(payload.tag, str) else "h2"
                current_heading_group = {
                    "article_number": parsed_num,
                    "article_title": trailing,
                    "heading_tag": htag,
                    "items": [],
                    "source_locator": f"{htag}[article={parsed_num}]#{heading_counter}",
                }
            elif h_status == "invalid_article":
                _flush_heading_group()
                in_invalid_heading_scope = True
                doc_diagnostics.append(
                    ExtractionDiagnostic(
                        code="INVALID_ARTICLE_IDENTIFIER",
                        severity="quarantine",
                        detection_basis="structural_check",
                        message=f"Ambiguous or unsupported article heading '{heading_text}' requires human review.",
                        source_locator=loc,
                    )
                )
            elif (
                current_heading_group is not None
                and payload.tag > current_heading_group["heading_tag"]
            ):
                current_heading_group["items"].append(payload)
            else:
                _flush_heading_group()
                in_invalid_heading_scope = False
        elif kind in {"content", "text"}:
            if current_heading_group is not None:
                current_heading_group["items"].append(payload)
            else:
                orphan_text = payload if isinstance(payload, str) else _collect_inline_text(payload)
                if orphan_text:
                    reason_msg = (
                        "Substantive statutory text under ambiguous/invalid article heading requires human review."
                        if in_invalid_heading_scope
                        else "Orphaned statutory text or element found outside article containers; requires human boundary review."
                    )
                    doc_diagnostics.append(
                        ExtractionDiagnostic(
                            code="UNEXPECTED_ARTICLE_BOUNDARY",
                            severity="quarantine",
                            detection_basis="structural_check",
                            message=reason_msg,
                            source_locator=loc,
                        )
                    )

    _flush_heading_group()

    low_fidelity_diag: ExtractionDiagnostic | None = None
    if validated_score is not None and validated_score < EXTRACTION_FIDELITY_THRESHOLD:
        low_fidelity_diag = ExtractionDiagnostic(
            code="LOW_EXTRACTION_FIDELITY",
            severity="quarantine",
            detection_basis="structural_check",
            message=(
                f"Measured extraction fidelity score {validated_score:.3f} is below "
                f"RV-03 threshold {EXTRACTION_FIDELITY_THRESHOLD:.2f}."
            ),
            source_locator="html:document",
        )

    historical_diag = hist_diags[0] if hist_diags else None
    remaining_doc_diags = [d for d in doc_diagnostics if d not in hist_diags]

    if not raw_articles_data:
        has_body_text = bool(_collect_inline_text(primary_root))
        code = "UNSUPPORTED_HTML_LAYOUT" if has_body_text else "MISSING_STATUTORY_STRUCTURE"
        remaining_doc_diags.append(
            ExtractionDiagnostic(
                code=code,
                severity="quarantine",
                detection_basis="structural_check",
                message="No recognizable statutory article containers or headings found in HTML DOM.",
                source_locator="html/body",
            )
        )

    articles, all_diagnostics, review_queue = _build_articles_and_review_queue(
        raw_articles_data,
        remaining_doc_diags,
        source_id=source_id,
        document_id=document_id,
        snapshot_sha256=snapshot_sha256,
        bundle_method="html_dom",
        measured_fidelity_score=validated_score,
        low_fidelity_diag=low_fidelity_diag,
        historical_diag=historical_diag,
    )

    requires_review = bool(review_queue) or any(d.severity == "quarantine" for d in all_diagnostics)

    bundle_dict: dict[str, Any] = {
        "schema_version": _CURRENT_SCHEMA,
        "document_id": document_id,
        "source_id": source_id,
        "snapshot_sha256": snapshot_sha256,
        "language": language,
        "is_authoritative": is_authoritative,
        "authenticity_tier": authenticity_tier,
        "redistribution_clearance": redistribution_clearance,
        "artifact_type": "raw_html",
        "extraction_method": "html_dom",
        "source_role": source_role,
        "is_historical_unamended_source": is_hist,
        "historical_source_edition": historical_edition,
        "requested_historical_edition": historical_edition,
        "verified_historical_lineage": verified_hist,
        "historical_provenance_status": hist_status,
        "historical_evidence_source_id": hist_src_id,
        "historical_evidence_snapshot_sha256": hist_sha,
        "is_synthetic_fixture": is_synthetic,
        "title": title,
        "headings": headings,
        "articles": tuple(articles),
        "pages": (),
        "diagnostics": tuple(all_diagnostics),
        "review_queue": tuple(review_queue),
        "cmap_corruption_detected": False,
        "cmap_suspicion_detected": False,
        "ocr_required": False,
        "requires_human_review": requires_review,
        "extraction_fidelity_score_summary": validated_score,
    }
    return _finalize_bundle(bundle_dict)


def _has_usable_text(text: str) -> bool:
    """Require a visible character beyond whitespace, formatting and damaged glyph markers."""
    return any(
        not ch.isspace()
        and ch != "\ufffd"
        and unicodedata.category(ch) not in {"Cc", "Cf", "Cn", "Cs", "Mn", "Me"}
        for ch in text
    )


def analyze_pdf_page_cmap(
    page_number: int,
    raw_text: str,
    *,
    language: Literal["ar", "en"],
    image_count: int = 0,
    drawing_count: int = 0,
    reading_order_ambiguous: bool = False,
    decoder_used_cid_fallback: bool = False,
) -> tuple[bool, bool, bool, list[ExtractionDiagnostic]]:
    """Conservatively analyze extracted PDF page text for CMap corruption & OCR triggers.

    Compare decoder output with and without CID fallback to detect unresolved mappings.
    Character observations alone (including a literal replacement glyph) warrant review.
    A decoder fallback proves a mapping gap during extraction, regardless of its source.
    Clean heuristic results cannot rule out subtle semantic glyph swaps.
    """
    diagnostics: list[ExtractionDiagnostic] = []
    direct_corruption = False
    suspicion = False
    ocr_required = False
    locator = f"pdf:page={page_number}"

    # 1. Directly observed encoding/mapping corruption markers
    if "\ufffd" in raw_text:
        direct_corruption = decoder_used_cid_fallback
        suspicion = not decoder_used_cid_fallback
        detail = (
            "Decoder used CID fallback for unresolved glyphs"
            if decoder_used_cid_fallback
            else "Unicode replacement character (U+FFFD) observed"
        )
        diagnostics.append(
            ExtractionDiagnostic(
                code="CMAP_REPLACEMENT_CHAR",
                severity="quarantine",
                detection_basis="direct_observation",
                message=f"{detail} on page {page_number}.",
                page_number=page_number,
                source_locator=locator,
            )
        )

    codepoints = set(map(ord, raw_text))
    observed_anomalies = (
        (
            "CMAP_PUA_GLYPH",
            any(
                0xE000 <= cp <= 0xF8FF or 0xF0000 <= cp <= 0xFFFFD or 0x100000 <= cp <= 0x10FFFD
                for cp in codepoints
            ),
            "Private-use glyph",
        ),
        (
            "CMAP_NONCHARACTER",
            any(0xFDD0 <= cp <= 0xFDEF or (cp & 0xFFFF) >= 0xFFFE for cp in codepoints),
            "Unicode noncharacter",
        ),
        (
            "CMAP_UNEXPECTED_CONTROL_CHAR",
            any(cp < 32 and cp not in {9, 10, 13} or cp == 127 for cp in codepoints),
            "Unexpected ASCII control character",
        ),
    )
    for code, present, description in observed_anomalies:
        if present:
            suspicion = True
            diagnostics.append(
                ExtractionDiagnostic(
                    code=code,
                    severity="quarantine",
                    detection_basis="direct_observation",
                    message=f"{description} observed on page {page_number}; mapping cause unverified.",
                    page_number=page_number,
                    source_locator=locator,
                )
            )

    # 2. Contextual Arabic Presentation Forms (exclude U+FEFF BOM and valid compatibility ligatures)
    # Valid compatibility/honorific ligatures: U+FD3E/U+FD3F, U+FDF0..U+FDFD, and standalone Lam-Alef U+FEFB/U+FEFC
    _valid_compat_ligatures = frozenset({"\ufd3e", "\ufd3f", "\ufefb", "\ufefc"})
    contextual_pres_b = sum(
        1 for ch in raw_text if 0xFE70 <= ord(ch) <= 0xFEFE and ch not in _valid_compat_ligatures
    )
    contextual_pres_a = sum(
        1
        for ch in raw_text
        if 0xFB50 <= ord(ch) <= 0xFDFF
        and not (0xFDF0 <= ord(ch) <= 0xFDFD)
        and ch not in _valid_compat_ligatures
    )
    if contextual_pres_b >= 1 or contextual_pres_a >= 3:
        suspicion = True
        diagnostics.append(
            ExtractionDiagnostic(
                code="CMAP_PRESENTATION_FORM_SUSPICION",
                severity="quarantine",
                detection_basis="heuristic_suspicion",
                message=(
                    f"Contextual Arabic presentation-form glyphs observed on page {page_number}; "
                    "possible ToUnicode CMap shaping artifact requiring human review."
                ),
                page_number=page_number,
                source_locator=locator,
            )
        )

    # 3. Heuristic checks (scanned/inline-image page -> OCR, mojibake distribution, column overlap)
    stripped = raw_text.strip()
    if not _has_usable_text(raw_text) and (image_count > 0 or drawing_count > 0):
        ocr_required = True
        suspicion = True
        diagnostics.append(
            ExtractionDiagnostic(
                code="OCR_REQUIRED",
                severity="quarantine",
                detection_basis="heuristic_suspicion",
                message=f"Page {page_number} contains visual/image objects with empty extracted text layer; OCR required.",
                page_number=page_number,
                source_locator=locator,
            )
        )
    elif language == "ar" and len(stripped) >= 10:
        non_ws = [ch for ch in stripped if not ch.isspace() and ch != "\ufeff"]
        arabic_count = sum(1 for ch in non_ws if 0x0600 <= ord(ch) <= 0x06FF)
        latin1_mojibake = sum(1 for ch in non_ws if 0x00C0 <= ord(ch) <= 0x00FF)
        symbol_count = sum(
            1
            for ch in non_ws
            if not (
                ch.isalnum()
                or 0x0600 <= ord(ch) <= 0x06FF
                or 0xFDF0 <= ord(ch) <= 0xFDFD
                or ch in ".,;:()-/\"'،؛؟٪﴿﴾"
            )
        )
        english_words = re.findall(r"[A-Za-z]{2,}", stripped)
        if latin1_mojibake >= 3 and (latin1_mojibake / max(len(non_ws), 1)) > 0.15:
            suspicion = True
            diagnostics.append(
                ExtractionDiagnostic(
                    code="CMAP_ABNORMAL_CHAR_DISTRIBUTION",
                    severity="quarantine",
                    detection_basis="heuristic_suspicion",
                    message=f"High Latin-1 mojibake ratio detected in Arabic PDF page {page_number}.",
                    page_number=page_number,
                    source_locator=locator,
                )
            )
        elif arabic_count < 3 and not english_words and (symbol_count / max(len(non_ws), 1)) > 0.35:
            suspicion = True
            diagnostics.append(
                ExtractionDiagnostic(
                    code="CMAP_ABNORMAL_CHAR_DISTRIBUTION",
                    severity="quarantine",
                    detection_basis="heuristic_suspicion",
                    message=f"Abnormal symbol/noise ratio without valid Arabic or English text on page {page_number}.",
                    page_number=page_number,
                    source_locator=locator,
                )
            )

    if reading_order_ambiguous:
        suspicion = True
        diagnostics.append(
            ExtractionDiagnostic(
                code="CMAP_UNSUPPORTED_READING_ORDER",
                severity="quarantine",
                detection_basis="heuristic_suspicion",
                message=f"Ambiguous multi-column reading order detected on page {page_number}.",
                page_number=page_number,
                source_locator=locator,
            )
        )

    return direct_corruption, suspicion, ocr_required, diagnostics


def _page_has_ambiguous_columns(page_dict: dict[str, Any]) -> bool:
    """Detect horizontally disjoint lines sharing vertical bands (multi-column reading risk)."""
    line_boxes: list[tuple[float, float, float, float]] = []
    for block in page_dict.get("blocks", ()):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            spans = line.get("spans", ())
            text = "".join(str(sp.get("text", "")) for sp in spans).strip()
            bbox = line.get("bbox")
            if text and bbox and len(bbox) == 4:
                line_boxes.append((float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])))

    for i, (x0_1, y0_1, x1_1, y1_1) in enumerate(line_boxes):
        h1 = max(y1_1 - y0_1, 1.0)
        for x0_2, y0_2, x1_2, y1_2 in line_boxes[i + 1 :]:
            overlap_y = min(y1_1, y1_2) - max(y0_1, y0_2)
            # Same vertical band AND horizontally disjoint with wide gap (> 40pt)
            if overlap_y > 0.5 * h1 and (x0_2 - x1_1 > 40 or x0_1 - x1_2 > 40):
                return True
    return False


def _count_page_visual_images(page: Any, page_dict: dict[str, Any]) -> int:
    """Count displayed XRef and inline images on a PDF page."""
    xref_images = len(page.get_images(full=False))
    info_images = len(page.get_image_info(xrefs=True))
    block_images = sum(1 for block in page_dict.get("blocks", ()) if block.get("type") == 1)
    return max(xref_images, info_images, block_images)


def extract_pdf_bytes(
    content: bytes,
    *,
    source_id: str,
    document_id: str,
    language: Literal["ar", "en"],
    is_authoritative: bool,
    authenticity_tier: AuthenticityTier,
    redistribution_clearance: RedistributionClearance,
    source_role: SourceRole = "extraction_primary",
    historical_edition: str | None = None,
    historical_evidence: HistoricalSourceEvidence | None = None,
    measured_fidelity_score: float | None = None,
    ocr_text_override: dict[int, str] | None = None,
    allow_synthetic: bool = False,
    max_bytes: int = MAX_EXTRACTION_BYTES,
) -> ExtractionBundle:
    """Fallback PDF extraction via PyMuPDF with multi-page continuity, CMap gate, and OCR review."""
    import pymupdf

    is_synthetic = _validate_synthetic_boundary(source_id, document_id, allow_synthetic)
    if is_authoritative and language != "ar":
        raise ValueError("Authoritative sources must be Arabic ('ar')")
    validated_score = _validate_fidelity_score(measured_fidelity_score)
    if not content:
        raise ExtractionError("Empty PDF content")
    if len(content) > max_bytes:
        raise ExtractionError(f"PDF size exceeds maximum extraction limit of {max_bytes} bytes")
    if not re.match(rb"%PDF-[12]\.[0-9][\r\n]", content) or not content.rstrip().endswith(b"%%EOF"):
        raise ExtractionError("Malformed or truncated PDF missing header or %%EOF trailer")

    snapshot_sha256 = hashlib.sha256(content).hexdigest().lower()
    (
        is_hist,
        verified_hist,
        hist_status,
        hist_src_id,
        hist_sha,
        hist_diags,
    ) = _resolve_historical_classification(
        historical_edition=historical_edition,
        historical_evidence=historical_evidence,
        source_id=source_id,
        document_id=document_id,
        snapshot_sha256=snapshot_sha256,
        is_synthetic=is_synthetic,
    )

    try:
        doc = pymupdf.open(stream=content, filetype="pdf")
    except (ValueError, RuntimeError) as exc:
        raise ExtractionError(f"Malformed PDF document: {exc}") from exc

    pages_out: list[PageExtraction] = []
    doc_diagnostics: list[ExtractionDiagnostic] = list(hist_diags)
    any_corrupt = False
    any_suspect = False
    any_ocr_req = False
    ocr_pages: set[int] = set()
    bold_pdf_lines: dict[int, set[str]] = {}
    total_text_bytes = 0

    with doc:
        if not doc.is_pdf or doc.is_encrypted or doc.page_count == 0:
            raise ExtractionError("Malformed, encrypted, or empty PDF document")
        if doc.page_count > MAX_PDF_PAGES:
            raise ExtractionError(f"PDF exceeds maximum page limit ({MAX_PDF_PAGES})")

        if ocr_text_override is not None:
            if not isinstance(ocr_text_override, dict):
                raise ExtractionError(
                    "ocr_text_override must be a mapping of 1-based page numbers to text"
                )
            for p_key, p_val in ocr_text_override.items():
                if isinstance(p_key, bool) or not isinstance(p_key, int):
                    raise ExtractionError(f"Invalid OCR override page identifier: {p_key!r}")
                if p_key < 1 or p_key > doc.page_count:
                    raise ExtractionError(
                        f"OCR override page {p_key} is out of range for {doc.page_count}-page PDF"
                    )
                if not isinstance(p_val, str):
                    raise ExtractionError(f"OCR override text for page {p_key} must be a string")

        for page_index in range(doc.page_count):
            page_num = page_index + 1
            page = doc[page_index]
            text_flags = pymupdf.TEXTFLAGS_TEXT
            cid_flag = pymupdf.TEXT_USE_CID_FOR_UNKNOWN_UNICODE
            raw_text = str(page.get_text("text", flags=text_flags & ~cid_flag))
            used_cid_fallback = "\ufffd" in raw_text and raw_text != page.get_text(
                "text", flags=text_flags | cid_flag
            )
            total_text_bytes += len(raw_text.encode("utf-8"))
            if total_text_bytes > MAX_PDF_EXTRACTED_TEXT_BYTES:
                raise ExtractionError(
                    f"Extracted PDF text exceeds maximum limit ({MAX_PDF_EXTRACTED_TEXT_BYTES} bytes)"
                )

            page_dict = page.get_text("dict")
            bold_lines: set[str] = set()
            other_lines: set[str] = set()
            for block in page_dict.get("blocks", ()):
                for line in block.get("lines", ()):
                    spans = [span for span in line.get("spans", ()) if span["text"].strip()]
                    text_line = _clean_dom_text("".join(span["text"] for span in spans))
                    if spans and all(span["flags"] & pymupdf.TEXT_FONT_BOLD for span in spans):
                        bold_lines.add(text_line)
                    elif text_line:
                        other_lines.add(text_line)
            bold_pdf_lines[page_num] = bold_lines - other_lines
            image_count = _count_page_visual_images(page, page_dict)
            drawing_count = len(page.get_drawings())
            ambiguous_cols = _page_has_ambiguous_columns(page_dict)

            corrupt, suspect, ocr_req, page_diags = analyze_pdf_page_cmap(
                page_num,
                raw_text,
                language=language,
                image_count=image_count,
                drawing_count=drawing_count,
                reading_order_ambiguous=ambiguous_cols,
                decoder_used_cid_fallback=used_cid_fallback,
            )

            effective_text = raw_text
            if ocr_text_override is not None and page_num in ocr_text_override:
                override_text = ocr_text_override[page_num]
                if not _has_usable_text(override_text):
                    page_diags.append(
                        ExtractionDiagnostic(
                            code="OCR_OVERRIDE_BLANK",
                            severity="quarantine" if ocr_req else "warning",
                            detection_basis="structural_check",
                            message=f"OCR override on page {page_num} contained no usable text and was ignored.",
                            page_number=page_num,
                            source_locator=f"pdf:page={page_num}",
                        )
                    )
                elif ocr_req:
                    total_text_bytes += len(override_text.encode("utf-8"))
                    if total_text_bytes > MAX_PDF_EXTRACTED_TEXT_BYTES:
                        raise ExtractionError(
                            "Extracted PDF and OCR text exceed the extraction limit"
                        )
                    ocr_pages.add(page_num)
                    ocr_req = False
                    effective_text = override_text
                    page_diags = [d for d in page_diags if d.code != "OCR_REQUIRED"]
                    page_diags.append(
                        ExtractionDiagnostic(
                            code="OCR_USED_REVIEW_REQUIRED",
                            severity="quarantine",
                            detection_basis="structural_check",
                            message=f"OCR text supplied for scanned page {page_num}; mandatory RV-03 human review required.",
                            page_number=page_num,
                            source_locator=f"pdf:page={page_num}",
                        )
                    )
                else:
                    # Non-OCR page received an override; reject silent replacement without review
                    page_diags.append(
                        ExtractionDiagnostic(
                            code="OCR_OVERRIDE_UNEXPECTED",
                            severity="quarantine",
                            detection_basis="structural_check",
                            message=(
                                f"OCR override supplied for page {page_num} which already has an embedded text layer."
                            ),
                            page_number=page_num,
                            source_locator=f"pdf:page={page_num}",
                        )
                    )

            any_corrupt = any_corrupt or corrupt
            any_suspect = any_suspect or suspect
            any_ocr_req = any_ocr_req or ocr_req
            doc_diagnostics.extend(page_diags)

            pages_out.append(
                PageExtraction(
                    page_number=page_num,
                    raw_text=effective_text,
                    char_count=len(effective_text),
                    image_count=image_count,
                    drawing_count=drawing_count,
                    reading_order_ambiguous=ambiguous_cols,
                    cmap_corruption_detected=corrupt,
                    cmap_suspicion_detected=suspect,
                    ocr_required=ocr_req,
                    diagnostics=tuple(page_diags),
                )
            )

    low_fidelity_diag: ExtractionDiagnostic | None = None
    if validated_score is not None and validated_score < EXTRACTION_FIDELITY_THRESHOLD:
        low_fidelity_diag = ExtractionDiagnostic(
            code="LOW_EXTRACTION_FIDELITY",
            severity="quarantine",
            detection_basis="structural_check",
            message=(
                f"Measured extraction fidelity score {validated_score:.3f} is below "
                f"RV-03 threshold {EXTRACTION_FIDELITY_THRESHOLD:.2f}."
            ),
            source_locator="pdf:document",
        )

    # Multi-page stateful article extraction across page boundaries (F-01 / F-05)
    raw_articles_data: list[dict[str, Any]] = []
    page_by_num = {pg.page_number: pg for pg in pages_out}
    active: dict[str, Any] | None = None
    in_ambiguous_gap = False
    pdf_article_seq = 0

    def _flush_active_pdf_article() -> None:
        nonlocal active, pdf_article_seq
        if active is None:
            return
        pdf_article_seq += 1
        art_no = active["article_number"]
        art_title = active["article_title"]
        sep = active["sep"]
        buf_lines: list[str] = active["buf"]
        pages_used: list[int] = active["pages_used"]
        p_start = active["page_start"]
        p_end = active["page_end"]
        loc = f"pdf:page={p_start}:article={art_no}#{pdf_article_seq}"

        art_diags: list[ExtractionDiagnostic] = []
        separates_title = active["heading_is_bold"] and active.get("first_body_is_bold") is False
        if art_title and not separates_title:
            # Punctuation alone cannot establish whether the suffix is a title.
            if buf_lines or sep != ":" or active["heading_is_bold"]:
                art_diags.append(
                    ExtractionDiagnostic(
                        code="AMBIGUOUS_ARTICLE_HEADING_TEXT",
                        severity="quarantine",
                        detection_basis="structural_check",
                        message=f"Inline text after Article '{art_no}' identifier may be title or statutory body.",
                        page_number=p_start,
                        source_locator=loc,
                    )
                )
            buf_lines = [art_title, *buf_lines]
            art_title = None
        txt = "\n".join(buf_lines).strip()

        page_quarantine_diags = [
            d
            for pno in pages_used
            for d in page_by_num[pno].diagnostics
            if d.severity == "quarantine"
        ]
        if not txt:
            art_diags.append(
                ExtractionDiagnostic(
                    code="EMPTY_ARTICLE_BODY",
                    severity="quarantine",
                    detection_basis="structural_check",
                    message=f"Article '{art_no}' has an empty body.",
                    page_number=p_start,
                    source_locator=loc,
                )
            )

        art_method: Literal["pdf_text", "ocr"] = (
            "ocr" if any(pno in ocr_pages for pno in pages_used) else "pdf_text"
        )
        raw_articles_data.append(
            {
                "article_number": art_no,
                "article_title": art_title,
                "text": txt,
                "clauses": (),
                "source_locator": loc,
                "page_start": p_start,
                "page_end": p_end,
                "extraction_method": art_method,
                "cmap_corruption_detected": any(
                    page_by_num[p].cmap_corruption_detected for p in pages_used
                ),
                "cmap_suspicion_detected": any(
                    page_by_num[p].cmap_suspicion_detected for p in pages_used
                ),
                "diags": art_diags,
                "page_quarantine_diags": page_quarantine_diags,
            }
        )
        active = None

    for pg in pages_out:
        if not _has_usable_text(pg.raw_text):
            if active is not None and any(d.severity == "quarantine" for d in pg.diagnostics):
                active["pages_used"].append(pg.page_number)
                active["page_end"] = pg.page_number
            continue
        cleaned = _clean_dom_text(pg.raw_text)
        styled_lines = bold_pdf_lines[pg.page_number] if pg.page_number not in ocr_pages else set()
        for line_index, ln in enumerate(cleaned.split("\n"), start=1):
            line_locator = f"pdf:page={pg.page_number}/line[{line_index}]"
            h_status, parsed_num, sep, trailing = _parse_article_heading(
                ln, allow_unseparated_title=False
            )
            if h_status == "valid" and parsed_num is not None:
                _flush_active_pdf_article()
                in_ambiguous_gap = False
                active = {
                    "article_number": parsed_num,
                    "article_title": trailing,
                    "sep": sep,
                    "heading_is_bold": ln in styled_lines,
                    "buf": [],
                    "page_start": pg.page_number,
                    "page_end": pg.page_number,
                    "pages_used": [pg.page_number],
                }
            elif h_status == "invalid_article":
                _flush_active_pdf_article()
                in_ambiguous_gap = True
                doc_diagnostics.append(
                    ExtractionDiagnostic(
                        code="INVALID_ARTICLE_IDENTIFIER",
                        severity="quarantine",
                        detection_basis="structural_check",
                        message=f"Ambiguous or unsupported article heading '{ln}' on page {pg.page_number}.",
                        page_number=pg.page_number,
                        source_locator=line_locator,
                    )
                )
            elif active is not None:
                if not active["buf"] and pg.page_number not in ocr_pages:
                    active["first_body_is_bold"] = ln in styled_lines
                active["buf"].append(ln)
                active["page_end"] = pg.page_number
                if pg.page_number not in active["pages_used"]:
                    active["pages_used"].append(pg.page_number)
            else:
                # Substantive text before first valid article or following an ambiguous heading
                doc_diagnostics.append(
                    ExtractionDiagnostic(
                        code="UNRESOLVED_CONTINUATION"
                        if in_ambiguous_gap
                        else "UNEXPECTED_ARTICLE_BOUNDARY",
                        severity="quarantine",
                        detection_basis="structural_check",
                        message=(
                            f"Orphaned or unresolved statutory text on page {pg.page_number} outside any valid article heading."
                        ),
                        page_number=pg.page_number,
                        source_locator=line_locator,
                    )
                )

    _flush_active_pdf_article()

    if not raw_articles_data:
        has_any_text = any(bool(_clean_dom_text(pg.raw_text)) for pg in pages_out)
        if has_any_text:
            doc_diagnostics.append(
                ExtractionDiagnostic(
                    code="MISSING_STATUTORY_STRUCTURE",
                    severity="quarantine",
                    detection_basis="structural_check",
                    message="No recognizable statutory article headings found across PDF pages.",
                    source_locator="pdf:document",
                )
            )
        elif not any(d.severity == "quarantine" for d in doc_diagnostics):
            doc_diagnostics.append(
                ExtractionDiagnostic(
                    code="MISSING_STATUTORY_STRUCTURE",
                    severity="quarantine",
                    detection_basis="structural_check",
                    message="PDF contains no extractable text or recognizable visual structure.",
                    source_locator="pdf:document",
                )
            )

    bundle_method: Literal["pdf_text", "ocr"] = "ocr" if ocr_pages else "pdf_text"
    historical_diag = hist_diags[0] if hist_diags else None
    remaining_doc_diags = [d for d in doc_diagnostics if d not in hist_diags]

    articles, all_diagnostics, review_queue = _build_articles_and_review_queue(
        raw_articles_data,
        remaining_doc_diags,
        source_id=source_id,
        document_id=document_id,
        snapshot_sha256=snapshot_sha256,
        bundle_method=bundle_method,
        measured_fidelity_score=validated_score,
        low_fidelity_diag=low_fidelity_diag,
        historical_diag=historical_diag,
        ocr_pages=frozenset(ocr_pages),
    )

    requires_review = (
        bool(review_queue)
        or bool(ocr_pages)
        or any_corrupt
        or any_suspect
        or any_ocr_req
        or any(d.severity == "quarantine" for d in all_diagnostics)
    )

    bundle_dict: dict[str, Any] = {
        "schema_version": _CURRENT_SCHEMA,
        "document_id": document_id,
        "source_id": source_id,
        "snapshot_sha256": snapshot_sha256,
        "language": language,
        "is_authoritative": is_authoritative,
        "authenticity_tier": authenticity_tier,
        "redistribution_clearance": redistribution_clearance,
        "artifact_type": "raw_pdf",
        "extraction_method": bundle_method,
        "source_role": source_role,
        "is_historical_unamended_source": is_hist,
        "historical_source_edition": historical_edition,
        "requested_historical_edition": historical_edition,
        "verified_historical_lineage": verified_hist,
        "historical_provenance_status": hist_status,
        "historical_evidence_source_id": hist_src_id,
        "historical_evidence_snapshot_sha256": hist_sha,
        "is_synthetic_fixture": is_synthetic,
        "title": None,
        "headings": (),
        "articles": tuple(articles),
        "pages": tuple(pages_out),
        "diagnostics": tuple(all_diagnostics),
        "review_queue": tuple(review_queue),
        "cmap_corruption_detected": any_corrupt,
        "cmap_suspicion_detected": any_suspect,
        "ocr_required": any_ocr_req,
        "requires_human_review": requires_review,
        "extraction_fidelity_score_summary": validated_score,
    }
    return _finalize_bundle(bundle_dict)


def extract_from_snapshot(
    source: LegalSource,
    snapshot_root: Path,
    *,
    historical_edition: str | None = None,
    historical_evidence: HistoricalSourceEvidence | None = None,
    measured_fidelity_score: float | None = None,
    ocr_text_override: dict[int, str] | None = None,
    allow_synthetic: bool = False,
    max_bytes: int = MAX_EXTRACTION_BYTES,
) -> ExtractionBundle:
    """Resolve snapshot path from LegalSource, verify exact bytes once, and extract deterministically."""
    source = LegalSource.model_validate(source.model_dump())
    _validate_synthetic_boundary(source.source_id, source.document_id, allow_synthetic)
    validated_score = _validate_fidelity_score(measured_fidelity_score)

    if source.artifact_type not in ("raw_html", "raw_pdf"):
        raise ExtractionError(
            f"Extraction requires raw_html or raw_pdf snapshot, got {source.artifact_type!r}"
        )

    if historical_evidence is not None and source.attestation_id is not None:
        if historical_evidence.attestation_id != source.attestation_id:
            raise SnapshotIntegrityError(
                "HistoricalSourceEvidence attestation_id mismatches LegalSource attestation_id"
            )

    ext = "html" if source.artifact_type == "raw_html" else "pdf"
    expected_path = compute_snapshot_path(snapshot_root, source.sha256, ext)
    expected_rel = expected_path.relative_to(snapshot_root.resolve()).as_posix()
    if source.local_path.replace("\\", "/") != expected_rel:
        raise SnapshotIntegrityError(
            f"LegalSource local_path '{source.local_path}' mismatches canonical snapshot '{expected_rel}'"
        )

    # Single-open read & checksum verification avoids check-then-reopen TOCTOU gaps
    content = _read_snapshot_single_open(
        expected_path, expected_sha256=source.sha256, max_bytes=max_bytes
    )

    if source.artifact_type == "raw_html":
        return extract_html_bytes(
            content,
            source_id=source.source_id,
            document_id=source.document_id,
            language=source.language,
            is_authoritative=source.is_authoritative,
            authenticity_tier=source.authenticity_tier,
            redistribution_clearance=source.redistribution_clearance,
            source_role=source.source_role,
            historical_edition=historical_edition,
            historical_evidence=historical_evidence,
            measured_fidelity_score=validated_score,
            allow_synthetic=allow_synthetic,
            max_bytes=max_bytes,
        )

    return extract_pdf_bytes(
        content,
        source_id=source.source_id,
        document_id=source.document_id,
        language=source.language,
        is_authoritative=source.is_authoritative,
        authenticity_tier=source.authenticity_tier,
        redistribution_clearance=source.redistribution_clearance,
        source_role=source.source_role,
        historical_edition=historical_edition,
        historical_evidence=historical_evidence,
        measured_fidelity_score=validated_score,
        ocr_text_override=ocr_text_override,
        allow_synthetic=allow_synthetic,
        max_bytes=max_bytes,
    )


def extract_from_staged_source(
    staging_root: Path,
    source_id: str,
    *,
    document_id: str | None = None,
    historical_edition: str | None = None,
    historical_evidence: HistoricalSourceEvidence | None = None,
    measured_fidelity_score: float | None = None,
    ocr_text_override: dict[int, str] | None = None,
    allow_synthetic: bool = False,
) -> ExtractionBundle:
    """Resolve an accepted LegalSource from private staging manifest.json and extract it."""
    validated_score = _validate_fidelity_score(measured_fidelity_score)
    root = _private_root(staging_root)
    sources = _read_records(root / "manifest.json", TypeAdapter(list[LegalSource]))
    source = next((s for s in sources if s.source_id == source_id), None)
    if source is None:
        raise ExtractionError(f"Accepted source_id '{source_id}' not found in staging manifest")
    if document_id is not None and source.document_id != document_id:
        raise SnapshotIntegrityError(
            f"Staged source '{source_id}' binds document_id '{source.document_id}', not '{document_id}'"
        )
    return extract_from_snapshot(
        source,
        root,
        historical_edition=historical_edition,
        historical_evidence=historical_evidence,
        measured_fidelity_score=validated_score,
        ocr_text_override=ocr_text_override,
        allow_synthetic=allow_synthetic,
    )


_BUNDLE_ADAPTER = TypeAdapter(ExtractionBundle)
_REVIEW_QUEUE_ADAPTER = TypeAdapter(tuple[ReviewQueueItem, ...])


def verify_extraction_bundle(bundle: ExtractionBundle) -> ExtractionBundle:
    """Re-validate bundle schema, internal review invariants, canonical checksum, and JSON round-trip."""
    try:
        validated = ExtractionBundle.model_validate(bundle.model_dump())
    except Exception as exc:
        raise SnapshotIntegrityError(f"Invalid ExtractionBundle record: {exc}") from exc

    if validated.schema_version != _CURRENT_SCHEMA:
        raise SnapshotIntegrityError(
            f"Unsupported extraction schema for current evidence: {validated.schema_version!r}"
        )
    computed = _compute_bundle_canonical_hash(validated.model_dump(mode="json"))
    if computed != validated.canonical_output_sha256.lower():
        raise SnapshotIntegrityError(
            f"ExtractionBundle canonical_output_sha256 mismatch: expected {validated.canonical_output_sha256}, computed {computed}"
        )

    for item in validated.review_queue:
        if (
            item.source_id != validated.source_id
            or item.document_id != validated.document_id
            or item.snapshot_sha256.lower() != validated.snapshot_sha256.lower()
        ):
            raise SnapshotIntegrityError(
                f"ReviewQueueItem '{item.review_id}' does not match bundle provenance"
            )

    has_quarantine_diag = any(d.severity == "quarantine" for d in validated.diagnostics)
    needs_review = (
        has_quarantine_diag
        or validated.cmap_corruption_detected
        or validated.cmap_suspicion_detected
        or validated.ocr_required
        or validated.extraction_method == "ocr"
        or validated.historical_provenance_status == "unverified_claimed_edition"
    )
    if needs_review and not validated.requires_human_review:
        raise SnapshotIntegrityError(
            "Bundle has quarantine conditions but requires_human_review is False"
        )
    if validated.requires_human_review and not validated.review_queue:
        raise SnapshotIntegrityError("Bundle requires_human_review=True but review_queue is empty")
    if not validated.requires_human_review and validated.review_queue:
        raise SnapshotIntegrityError(
            "Bundle has review_queue items while requires_human_review is False"
        )

    if (
        validated.verified_historical_lineage
        or validated.historical_provenance_status == "verified_attested_historical"
    ):
        raise SnapshotIntegrityError(
            "Historical lineage requires independently accepted Gazette evidence. "
            "Re-extract the snapshot as an unresolved claim in fresh private staging."
        )

    # Verify deterministic JSON serialization round-trip
    raw_json = _BUNDLE_ADAPTER.dump_json(validated)
    round_tripped = _BUNDLE_ADAPTER.validate_json(raw_json)
    rt_hash = _compute_bundle_canonical_hash(round_tripped.model_dump(mode="json"))
    if rt_hash != validated.canonical_output_sha256.lower():
        raise SnapshotIntegrityError(
            "ExtractionBundle failed serialization round-trip checksum check"
        )

    return validated


def _read_and_verify_persisted_bundle(path: Path) -> ExtractionBundle:
    """Verify legacy bytes in their original shape, using their fields only for conflict checks."""
    _check_path(path)
    try:
        payload = json.loads(path.read_bytes())
        if not isinstance(payload, dict):
            raise ValueError("expected a JSON object")
    except (OSError, ValueError) as exc:
        raise SnapshotIntegrityError(
            f"Malformed persisted extraction bundle {path}: {exc}"
        ) from exc
    schema_version = payload.get("schema_version")
    if schema_version not in (_CURRENT_SCHEMA, _PREVIOUS_SCHEMA):
        raise SnapshotIntegrityError(
            f"Unsupported persisted extraction schema {schema_version!r}: {path}"
        )
    try:
        bundle = _BUNDLE_ADAPTER.validate_python(payload)
    except ValueError as exc:
        raise SnapshotIntegrityError(
            f"Malformed persisted extraction bundle {path}: {exc}"
        ) from exc
    if _compute_bundle_canonical_hash(payload) != bundle.canonical_output_sha256.lower():
        kind = "Legacy" if schema_version == _PREVIOUS_SCHEMA else "Persisted"
        raise SnapshotIntegrityError(f"{kind} extraction canonical_output_sha256 mismatch: {path}")
    if schema_version == _PREVIOUS_SCHEMA:
        return bundle
    return verify_extraction_bundle(bundle)


def _reconcile_review_sidecar(review_dir: Path, bundle: ExtractionBundle) -> None:
    """Reconcile review sidecar file under lock to match bundle.review_queue exactly."""
    review_target = review_dir / f"{bundle.source_id}.review.json"
    _check_path(review_target)
    if bundle.review_queue:
        review_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _check_path(review_dir, directory=True)
        expected_bytes = _REVIEW_QUEUE_ADAPTER.dump_json(bundle.review_queue, indent=2) + b"\n"
        if review_target.exists():
            try:
                existing_items = _REVIEW_QUEUE_ADAPTER.validate_json(review_target.read_bytes())
            except ValueError:
                existing_items = ()
            if existing_items == bundle.review_queue:
                _sync_directory(review_dir)
                return
        with _staged_bytes(review_target, expected_bytes) as staged_review:
            os.replace(staged_review, review_target)
        _sync_directory(review_dir)
    else:
        if review_target.exists():
            review_target.unlink()
            _sync_directory(review_dir)


def persist_extraction(staging_root: Path, bundle: ExtractionBundle) -> Path:
    """Atomically store an intermediate ExtractionBundle inside private staging, enforcing isolation.

    Recomputes and verifies canonical_output_sha256, validates existing persisted artifacts,
    reconciles review sidecars under lock, never silently overwrites previously accepted
    evidence with different content, and never writes to production `data/official_sources/`.
    """
    bundle = verify_extraction_bundle(bundle)
    root = _private_root(staging_root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    extracted_dir = root / "extracted"
    review_dir = root / "review_queue"
    extracted_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_path(extracted_dir, directory=True)

    target = extracted_dir / f"{bundle.source_id}.{bundle.snapshot_sha256[:12]}.extraction.json"
    _check_path(target)

    with _manifest_lock(root):
        identical_retry = False
        for existing_file in sorted(extracted_dir.glob("*.extraction.json")):
            existing = _read_and_verify_persisted_bundle(existing_file)
            if existing.source_id == bundle.source_id:
                if existing.schema_version == _PREVIOUS_SCHEMA:
                    raise SnapshotIntegrityError(
                        f"Source '{bundle.source_id}' has a valid legacy extraction. "
                        "Re-extract from the immutable snapshot in fresh private staging."
                    )
                if existing == bundle and existing_file == target:
                    identical_retry = True
                    continue
                raise SnapshotIntegrityError(
                    f"Extraction evidence already accepted for source_id '{bundle.source_id}'; "
                    "cannot silently overwrite with different content."
                )

            if (
                existing.document_id == bundle.document_id
                and existing.is_historical_unamended_source != bundle.is_historical_unamended_source
            ):
                raise SecurityPolicyViolationError(
                    f"Historical source isolation violation: document_id '{bundle.document_id}' "
                    "cannot mix historical unamended and consolidated editions"
                )
            if (
                existing.snapshot_sha256 == bundle.snapshot_sha256
                and existing.is_historical_unamended_source != bundle.is_historical_unamended_source
            ):
                raise SecurityPolicyViolationError(
                    f"Historical source isolation violation: snapshot '{bundle.snapshot_sha256}' "
                    "cannot bind both historical unamended and consolidated sources"
                )

        if identical_retry:
            _reconcile_review_sidecar(review_dir, bundle)
            _sync_directory(extracted_dir)
            _sync_directory(root)
            return target

        # Publish review sidecar first (with rollback if bundle write fails) so target is never
        # visible without its authoritative matching review state.
        review_target = review_dir / f"{bundle.source_id}.review.json"
        _check_path(review_target)
        previous_review: bytes | None = (
            review_target.read_bytes() if review_target.exists() else None
        )
        wrote_review = False
        if bundle.review_queue:
            review_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            _check_path(review_dir, directory=True)
            review_bytes = _REVIEW_QUEUE_ADAPTER.dump_json(bundle.review_queue, indent=2) + b"\n"
            with _staged_bytes(review_target, review_bytes) as staged_review:
                os.replace(staged_review, review_target)
            wrote_review = True
        elif review_target.exists():
            review_target.unlink()

        bundle_bytes = _BUNDLE_ADAPTER.dump_json(bundle, indent=2) + b"\n"
        try:
            with _staged_bytes(target, bundle_bytes) as staged_bundle:
                os.replace(staged_bundle, target)
        except OSError:
            if wrote_review:
                if previous_review is None:
                    review_target.unlink(missing_ok=True)
                else:
                    with _staged_bytes(review_target, previous_review) as rollback_review:
                        os.replace(rollback_review, review_target)
                _sync_directory(review_dir)
            raise

        if review_dir.exists():
            _sync_directory(review_dir)
        _sync_directory(extracted_dir)
        _sync_directory(root)

    return target
