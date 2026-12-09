"""Determinism, DOM structure, security, and historical isolation tests for extractor (T-04)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from uae_lexagent.corpus.extractor import (
    GAZETTE_712_SOURCE_BLOCKER,
    ExtractionBundle,
    ExtractionError,
    extract_from_snapshot,
    extract_html_bytes,
    parse_article_identifier,
    persist_extraction,
    report_gazette_712_blocker,
)
from uae_lexagent.corpus.storage import (
    SecurityPolicyViolationError,
    SnapshotIntegrityError,
    store_snapshot,
)
from uae_lexagent.models import AuthenticityTier, LegalSource, RedistributionClearance

_SAMPLE_AR_STATUTE_HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head><meta charset="utf-8"><title>مرسوم بقانون اتحادي رقم 33 لسنة 2021</title></head>
<body>
  <nav class="site-nav"><a href="/">الرئيسية</a><a href="/laws">التشريعات</a></nav>
  <div class="cookie-banner">نستخدم ملفات تعريف الارتباط</div>
  <script>alert("xss should never execute");</script>
  <style>.hidden { display: none; }</style>
  <main id="legislation-content">
    <h1>مرسوم بقانون اتحادي رقم (33) لسنة 2021 بشأن تنظيم علاقات العمل</h1>
    <section class="law-article" data-article="9">
      <h2 class="article-title">المادة (9) — فترة التجربة</h2>
      <ol class="clauses">
        <li>يجوز لصاحب العمل تعيين العامل تحت التجربة لمدة لا تزيد على (6) أشهر.</li>
        <li>إذا رغب صاحب العمل في إنهاء خدمة العامل خلال فترة التجربة، وجب إخطاره خطياً قبل (14) يوماً على الأقل.
          <ol class="subclauses">
            <li>أ. يُحتسب الإخطار بالأيام.</li>
            <li>ب. لا يستحق العامل مكافأة نهاية خدمة عن فترة التجربة.</li>
          </ol>
        </li>
      </ol>
    </section>
    <section class="law-article" data-article="51">
      <h2 class="article-title">المادة (51) — مكافأة نهاية الخدمة</h2>
      <ol class="clauses">
        <li>يستحق العامل المواطن مكافأة نهاية الخدمة وفق تشريعات المعاشات.</li>
        <li>يستحق العامل الأجنبي الذي أكمل سنةً في الخدمة المستمرة مكافأةً تُحسب على الأساسي: 21 يوماً &amp; 30 يوماً.</li>
      </ol>
    </section>
  </main>
  <footer>حقوق النشر محفوظة</footer>
</body>
</html>
""".encode("utf-8")


def test_repeated_html_extraction_identical_canonical_hash() -> None:
    b1 = extract_html_bytes(
        _SAMPLE_AR_STATUTE_HTML,
        source_id="SRC_AR_HTML",
        document_id="FDL_33_2021_CURRENT",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.GOV_AUTOMATED_TLS_VERIFIED,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    b2 = extract_html_bytes(
        _SAMPLE_AR_STATUTE_HTML,
        source_id="SRC_AR_HTML",
        document_id="FDL_33_2021_CURRENT",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.GOV_AUTOMATED_TLS_VERIFIED,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    assert isinstance(b1, ExtractionBundle)
    assert b1.canonical_output_sha256 == b2.canonical_output_sha256
    assert b1.model_dump(mode="json") == b2.model_dump(mode="json")


def test_html_extraction_preserves_structure_entities_chrome_exclusion_and_dual_track() -> None:
    bundle = extract_html_bytes(
        _SAMPLE_AR_STATUTE_HTML,
        source_id="SRC_AR_HTML_2",
        document_id="FDL_33_2021_CURRENT",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    assert [a.article_number for a in bundle.articles] == ["9", "51"]

    art9 = bundle.articles[0]
    assert art9.article_title == "فترة التجربة"
    assert len(art9.clauses) == 4  # 2 top-level clauses + 2 nested subclauses
    assert art9.clauses[0].clause_number == "1"
    assert art9.clauses[1].clause_number == "2"
    assert art9.clauses[2].clause_number == "2"
    assert art9.clauses[2].subclause_number is not None
    # Chrome, cookie notice, script, footer MUST be excluded
    full_text = "\n".join(a.text for a in bundle.articles)
    assert "ملفات تعريف الارتباط" not in full_text
    assert "حقوق النشر" not in full_text
    assert "alert(" not in full_text

    # Entity decoding & dual-track fidelity: verbatim keeps 'سنةً' and '&', normalized simplifies
    art51 = bundle.articles[1]
    assert "21 يوماً & 30 يوماً" in art51.text
    assert "سنه" in art51.normalized_text
    assert art51.text != art51.normalized_text
    # Always unreviewed at extraction time
    assert art51.human_verification_status == "unreviewed"
    assert art51.publication_eligibility == "UNREVIEWED_STAGED"


def test_mixed_arabic_english_html_extraction() -> None:
    mixed_html = """<!DOCTYPE html>
    <html><body><main>
      <section class="law-article" data-article="60">
        <h2>المادة (60) — العقوبات</h2>
        <p>يُعاقب بغرامة لا تقل عن 100,000 AED وفقاً لأحكام FDL 9/2024.</p>
      </section>
    </main></body></html>""".encode("utf-8")
    bundle = extract_html_bytes(
        mixed_html,
        source_id="SRC_MIXED",
        document_id="DOC_MIXED",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    assert len(bundle.articles) == 1
    assert "100,000 AED" in bundle.articles[0].text
    assert "FDL 9/2024" in bundle.articles[0].normalized_text


def test_duplicate_and_empty_articles_flagged_never_silently_merged() -> None:
    dup_empty_html = """<!DOCTYPE html>
    <html><body><main>
      <section class="law-article" data-article="8">
        <h2>المادة (8)</h2>
        <p>النص الأول للمادة الثامنة.</p>
      </section>
      <section class="law-article" data-article="8">
        <h2>المادة (8)</h2>
        <p></p>
      </section>
    </main></body></html>""".encode("utf-8")
    bundle = extract_html_bytes(
        dup_empty_html,
        source_id="SRC_DUP",
        document_id="DOC_DUP",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    assert bundle.requires_human_review is True
    codes = {d.code for d in bundle.diagnostics}
    assert "DUPLICATE_ARTICLE_ID" in codes
    assert "EMPTY_ARTICLE_BODY" in codes


def test_ambiguous_missing_and_unsupported_html_layouts_flagged() -> None:
    no_articles_html = """<!DOCTYPE html>
    <html><body><main><div><table><tr><td>Raw table without article headings</td></tr></table></div></main></body></html>""".encode(
        "utf-8"
    )
    bundle = extract_html_bytes(
        no_articles_html,
        source_id="SRC_UNSUP",
        document_id="DOC_UNSUP",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    assert bundle.requires_human_review is True
    assert len(bundle.articles) == 0
    assert any(
        d.code in {"MISSING_STATUTORY_STRUCTURE", "UNSUPPORTED_HTML_LAYOUT"}
        for d in bundle.diagnostics
    )


def test_malformed_deeply_nested_and_challenge_html_rejected() -> None:
    challenge = b"<!DOCTYPE html><html><head><title>Just a moment...</title></head><body class='cf-chl-body'>Checking</body></html>"
    with pytest.raises(ExtractionError, match="challenge"):
        extract_html_bytes(
            challenge,
            source_id="SRC_CHALLENGE",
            document_id="DOC_CHALLENGE",
            language="ar",
            is_authoritative=True,
            authenticity_tier=AuthenticityTier.LEGACY_UNATTESTED,
            redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        )

    deep_html = (
        b"<!DOCTYPE html><html><body>"
        + b"<div>" * 160
        + b"<p>Deep</p>"
        + b"</div>" * 160
        + b"</body></html>"
    )
    with pytest.raises(ExtractionError, match="nesting depth"):
        extract_html_bytes(
            deep_html,
            source_id="SRC_DEEP",
            document_id="DOC_DEEP",
            language="en",
            is_authoritative=False,
            authenticity_tier=AuthenticityTier.LEGACY_UNATTESTED,
            redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        )


def test_snapshot_hash_mismatch_rejected_single_open_toctou_safe(tmp_path: Path) -> None:
    target, digest = store_snapshot(_SAMPLE_AR_STATUTE_HTML, tmp_path, ext="html")
    # Corrupt file on disk after staging
    target.write_bytes(b"<!DOCTYPE html><html><body>Tampered</body></html>")
    source = LegalSource(
        source_id="TAMPERED_HTML",
        document_id="DOC_TAMPERED",
        language="ar",
        publisher="MOHRE",
        source_url="https://uaelegislation.gov.ae/ar/legislations/1541",
        local_path=target.relative_to(tmp_path.resolve()).as_posix(),
        retrieved_at="2026-11-26T10:00:00Z",
        sha256=digest,
        is_authoritative=True,
        artifact_type="raw_html",
        extraction_method="manual",
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        attestation_id="att-tamper",
    )
    with pytest.raises(SnapshotIntegrityError, match="checksum mismatch"):
        extract_from_snapshot(source, tmp_path)


def test_synthetic_fixture_isolation_and_production_immutability(tmp_path: Path) -> None:
    prod_dir = Path("data/official_sources").resolve()
    bundle = extract_html_bytes(
        _SAMPLE_AR_STATUTE_HTML,
        source_id="SYNTHETIC_TEST_ONLY_HTML",
        document_id="SYNTHETIC_TEST_ONLY_DOC",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        allow_synthetic=True,
    )
    assert bundle.is_synthetic_fixture is True
    # Attempting to extract synthetic ID without allow_synthetic=True or persist to production fails closed
    target, digest = store_snapshot(_SAMPLE_AR_STATUTE_HTML, tmp_path, ext="html")
    synthetic_source = LegalSource(
        source_id="SYNTHETIC_TEST_ONLY_SRC",
        document_id="FDL_33_2021_CURRENT",
        language="ar",
        publisher="MOHRE",
        source_url="https://uaelegislation.gov.ae/ar/legislations/1541",
        local_path=target.relative_to(tmp_path.resolve()).as_posix(),
        retrieved_at="2026-11-26T10:00:00Z",
        sha256=digest,
        is_authoritative=True,
        artifact_type="raw_html",
        extraction_method="manual",
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        attestation_id="att-syn",
    )
    with pytest.raises(SecurityPolicyViolationError, match="Synthetic"):
        extract_from_snapshot(synthetic_source, tmp_path, allow_synthetic=False)

    non_syn_bundle = extract_html_bytes(
        _SAMPLE_AR_STATUTE_HTML,
        source_id="REAL_STAGED_SRC",
        document_id="FDL_33_2021_CURRENT",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    with pytest.raises(SecurityPolicyViolationError):
        persist_extraction(prod_dir, non_syn_bundle)


def test_historical_gazette_712_and_consolidated_isolation(tmp_path: Path) -> None:
    hist_html = _SAMPLE_AR_STATUTE_HTML.replace(
        b"(6)",
        b"(6) \xd8\xb9\xd9\x82\xd8\xaf \xd9\x85\xd8\xad\xd8\xaf\xd8\xaf \xd8\xa8\xd8\xab\xd9\x84\xd8\xa7\xd8\xab \xd8\xb3\xd9\x86\xd9\x88\xd8\xa7\xd8\xaa",
    )
    consolidated_bundle = extract_html_bytes(
        _SAMPLE_AR_STATUTE_HTML,
        source_id="FDL_33_2021_AR_CONSOLIDATED",
        document_id="FDL_33_2021_CURRENT",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        historical_edition="consolidated_current",
    )
    historical_bundle = extract_html_bytes(
        hist_html,
        source_id="FDL_33_2021_AR_GAZETTE_712",
        document_id="FDL_33_2021_ORIGINAL_2021",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        historical_edition="gazette_712_2021_original",
    )
    assert historical_bundle.is_historical_unamended_source is True
    assert consolidated_bundle.is_historical_unamended_source is False
    assert historical_bundle.snapshot_sha256 != consolidated_bundle.snapshot_sha256

    persist_extraction(tmp_path, consolidated_bundle)
    persist_extraction(tmp_path, historical_bundle)

    # Attempting to bind the SAME document_id or snapshot hash to both historical and consolidated must FAIL
    mixed_doc_bundle = extract_html_bytes(
        hist_html,
        source_id="FDL_33_2021_AR_GAZETTE_712_MIXED",
        document_id="FDL_33_2021_CURRENT",  # collides with consolidated document_id!
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        historical_edition="gazette_712_2021_original",
    )
    with pytest.raises(SecurityPolicyViolationError, match="Historical source isolation"):
        persist_extraction(tmp_path, mixed_doc_bundle)

    # Same snapshot hash cannot cross historical/consolidated boundary
    same_hash_hist = extract_html_bytes(
        _SAMPLE_AR_STATUTE_HTML,  # identical bytes to consolidated_bundle!
        source_id="FDL_33_2021_AR_SAME_HASH",
        document_id="FDL_33_2021_OTHER_HIST",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        historical_edition="gazette_712_2021_original",
    )
    with pytest.raises(SecurityPolicyViolationError, match="Historical source isolation"):
        persist_extraction(tmp_path, same_hash_hist)

    blocker = report_gazette_712_blocker()
    assert blocker.blocker_code == GAZETTE_712_SOURCE_BLOCKER
    assert blocker.acquired is False
    assert blocker.derived_from_consolidated_forbidden is True


def test_interrupted_persist_cleanup_leaves_no_partial_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = extract_html_bytes(
        _SAMPLE_AR_STATUTE_HTML,
        source_id="SRC_FAIL_WRITE",
        document_id="DOC_FAIL_WRITE",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )

    def _boom(*args: object, **kwargs: object) -> None:
        raise OSError("Simulated disk failure during rename")

    monkeypatch.setattr("os.replace", _boom)
    with pytest.raises(OSError, match="Simulated disk failure"):
        persist_extraction(tmp_path, bundle)

    extracted_dir = tmp_path / "extracted"
    if extracted_dir.exists():
        assert list(extracted_dir.iterdir()) == []


def test_heading_delimited_layout_b_and_unexpected_boundaries(tmp_path: Path) -> None:
    # Layout B: heading-delimited statute (no section.law-article wrapper)
    layout_b_html = """<!DOCTYPE html>
    <html lang="ar"><body><main>
      <h1>المرسوم بقانون</h1>
      <h2>المادة (1) — التعريفات</h2>
      <p>يُقصد بالوزارة وزارة الموارد البشرية والتوطين.</p>
      <h2>المادة (2) — الأهداف</h2>
      <ol><li>تنظيم سوق العمل.</li></ol>
    </main></body></html>""".encode("utf-8")
    b_bundle = extract_html_bytes(
        layout_b_html,
        source_id="SRC_LAYOUT_B",
        document_id="DOC_LAYOUT_B",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.GOV_AUTOMATED_TLS_VERIFIED,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    assert [a.article_number for a in b_bundle.articles] == ["1", "2"]
    assert b_bundle.requires_human_review is False

    # Orphan text outside article containers + out-of-order numbering triggers UNEXPECTED_ARTICLE_BOUNDARY
    anomaly_html = """<!DOCTYPE html>
    <html><body><main>
      <p>نص قانوني غير مغلف خارج حاوية المادة قد يُسقط سهواً.</p>
      <section class="law-article" data-article="10"><h2>المادة (10)</h2><p>نص المادة العاشرة.</p></section>
      <section class="law-article" data-article="3"><h2>المادة (3)</h2><p>نص المادة الثالثة.</p></section>
    </main></body></html>""".encode("utf-8")
    anom = extract_html_bytes(
        anomaly_html,
        source_id="SRC_ANOM",
        document_id="DOC_ANOM",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    assert anom.requires_human_review is True
    assert any(d.code == "UNEXPECTED_ARTICLE_BOUNDARY" for d in anom.diagnostics)
    assert len(anom.review_queue) >= 1

    # End-to-end ingest_local -> extract_from_staged_source -> persist_extraction
    from datetime import datetime, timezone

    from uae_lexagent.corpus.acquisition import ingest_local
    from uae_lexagent.corpus.extractor import extract_from_staged_source
    from uae_lexagent.models import CorroborationType, ManualAttestation

    raw_html_file = tmp_path / "statute_b.html"
    raw_html_file.write_bytes(layout_b_html)
    att = ManualAttestation(
        attestation_id="att-b-1",
        source_id="STAGED_HTML_SRC",
        document_id="STAGED_HTML_DOC",
        captured_sha256=hashlib.sha256(layout_b_html).hexdigest(),
        operator_id="op-1",
        acquired_at_utc=datetime.now(timezone.utc),
        claimed_source_url="https://uaelegislation.gov.ae/ar/legislations/1541",
        portal_navigation_steps="Navigated to portal legislation page and captured UTF-8 DOM HTML.",
        capture_evidence_ref="evidence/dom.png",
        independent_cross_check_ref="none",
        independent_cross_check_passed=False,
        corroboration_type=CorroborationType.NONE_OPERATOR_ONLY,
    )
    staged_root = tmp_path / "staging"
    ingest_local(
        raw_html_file,
        att,
        "STAGED_HTML_DOC",
        "ar",
        "UAE Ministry of Justice",
        True,
        staged_root,
        artifact_type="raw_html",
    )
    extracted = extract_from_staged_source(staged_root, "STAGED_HTML_SRC")
    assert extracted.authenticity_tier is AuthenticityTier.OPERATOR_ATTESTED_ONLY
    assert [a.article_number for a in extracted.articles] == ["1", "2"]
    out_file = persist_extraction(staged_root, extracted)
    assert out_file.exists()


def test_f02_html_dom_order_inline_continuity_tables_and_removed_tails() -> None:
    html = (
        "<!DOCTYPE html><html lang='ar'><body><main>"
        "<section class='law-article' data-article='1'>"
        "<h2>المادة (1)</h2>"
        "Direct statutory intro"
        "<p>Not<br>permitted</p>"
        "<script>bad()</script>Following script statutory text"
        "<ol>"
        "<li>ل<em>ا</em> يجوز الفصل"
        "<ol><li>الفرع الأول</li><li>الفرع الثاني</li></ol>"
        "شرط لاحق بعد القوائم الفرعية."
        "</li>"
        "</ol>"
        "<div class='wrapper'><p>Paragraph one.</p><p>Paragraph two.</p></div>"
        "<table><tr><th>Item</th><th>Value</th></tr><tr><td>Cap</td><td>100 AED</td></tr></table>"
        "</section>"
        "<section class='law-article' data-article='2'>"
        "<h2>المادة (2)</h2>"
        "<table><tr><td colspan='2'>Merged schedule cell</td></tr></table>"
        "</section>"
        "</main></body></html>"
    ).encode("utf-8")

    bundle = extract_html_bytes(
        html,
        source_id="SRC_F02",
        document_id="DOC_F02",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    assert [a.article_number for a in bundle.articles] == ["1", "2"]
    art1 = bundle.articles[0]
    assert art1.review_required is False
    assert art1.text == (
        "Direct statutory intro\n"
        "Not\npermitted\n"
        "Following script statutory text\n"
        "لا يجوز الفصل\n"
        "الفرع الأول\n"
        "الفرع الثاني\n"
        "شرط لاحق بعد القوائم الفرعية.\n"
        "Paragraph one.\n"
        "Paragraph two.\n"
        "Item | Value\n"
        "Cap | 100 AED"
    )
    clause_texts = [c.text for c in art1.clauses]
    assert "لا يجوز الفصل" in clause_texts
    assert "Notpermitted" not in art1.text
    assert "ل ا يجوز" not in art1.text
    assert clause_texts.index("الفرع الثاني") < clause_texts.index("شرط لاحق بعد القوائم الفرعية.")
    assert "Paragraph one." in clause_texts and "Paragraph two." in clause_texts

    # Complex merged table preserved and explicitly quarantined (not silently discarded)
    art2 = bundle.articles[1]
    assert "Merged schedule cell" in art2.text
    assert art2.review_required is True
    assert art2.publication_eligibility == "QUARANTINED_REVIEW_REQUIRED"
    assert "UNSUPPORTED_HTML_STRUCTURE" in art2.review_reasons


def test_f03_mixed_explicit_and_heading_html_layouts_preserve_articles_1_2_3() -> None:
    mixed_html = (
        "<!DOCTYPE html><html><body><main>"
        "<h1>Federal Decree-Law</h1>"
        "<h2>Article 1 — Definitions</h2>"
        "<p>Definitions under heading layout.</p>"
        "<section class='law-article' data-article='2'>"
        "<h2>Article 2 — Scope</h2>"
        "<p>Scope under explicit container layout.</p>"
        "</section>"
        "<div class='tail-wrapper'>"
        "<h2>Article 3 — Applicability</h2>"
        "<p>Applicability under trailing heading layout.</p>"
        "</div>"
        "</main></body></html>"
    ).encode("utf-8")

    bundle = extract_html_bytes(
        mixed_html,
        source_id="SRC_F03_MIXED",
        document_id="DOC_F03_MIXED",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.GOV_AUTOMATED_TLS_VERIFIED,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    assert [a.article_number for a in bundle.articles] == ["1", "2", "3"]
    assert bundle.articles[0].text == "Definitions under heading layout."
    assert bundle.articles[1].text == "Scope under explicit container layout."
    assert bundle.articles[2].text == "Applicability under trailing heading layout."
    assert bundle.requires_human_review is False

    # Nested explicit containers trigger ambiguous ownership quarantine without duplicating content
    nested_html = (
        "<!DOCTYPE html><html><body><main>"
        "<section class='law-article' data-article='1'>"
        "<h2>Article 1</h2><p>Outer text.</p>"
        "<article data-article='2'><h3>Article 2</h3><p>Inner text.</p></article>"
        "</section>"
        "</main></body></html>"
    ).encode("utf-8")
    nested = extract_html_bytes(
        nested_html,
        source_id="SRC_F03_NESTED",
        document_id="DOC_F03_NESTED",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    assert [a.article_number for a in nested.articles] == ["1"]
    assert nested.requires_human_review is True
    assert "AMBIGUOUS_ARTICLE_STRUCTURE" in nested.articles[0].review_reasons


def test_f04_statutory_identifier_grammar_digits_ol_attributes_and_invalid_rejection() -> None:
    html = (
        "<!DOCTYPE html><html lang='ar'><body><main>"
        "<section class='law-article' data-article='۱۲'>"
        "<h2>Article (۱۲) — Extended Digits</h2>"
        "<p>(۳) First extended-digit clause.</p>"
        "<ol start='8'><li>Eighth clause.</li><li value='12'>Twelfth clause.</li></ol>"
        "</section>"
        "<section class='law-article' data-article='terms'>"
        "<h2>Terms and Conditions</h2>"
        "<p>Non-statutory section must not invent article number.</p>"
        "</section>"
        "</main></body></html>"
    ).encode("utf-8")

    bundle = extract_html_bytes(
        html,
        source_id="SRC_F04_HTML",
        document_id="DOC_F04_HTML",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    assert [a.article_number for a in bundle.articles] == ["12"]
    assert [c.clause_number for c in bundle.articles[0].clauses] == ["3", "8", "12"]
    assert "terms" not in {a.article_number for a in bundle.articles}
    assert bundle.requires_human_review is True
    assert any(d.code == "INVALID_ARTICLE_IDENTIFIER" for d in bundle.diagnostics)
    assert any("INVALID_ARTICLE_IDENTIFIER" in r.diagnostic_codes for r in bundle.review_queue)


def test_f05_html_review_queue_instance_preservation_and_out_of_order_quarantine() -> None:
    html = (
        "<!DOCTYPE html><html lang='ar'><body><main>"
        "<section class='law-article' data-article='10'>"
        "<h2>المادة (9)</h2>"
        "<ul><li>Unordered clause item.</li></ul>"
        "</section>"
        "<section class='law-article' data-article='3'>"
        "<h2>المادة (3)</h2>"
        "<p>Out-of-order article.</p>"
        "</section>"
        "</main></body></html>"
    ).encode("utf-8")

    bundle = extract_html_bytes(
        html,
        source_id="SRC_F05_HTML",
        document_id="DOC_F05_HTML",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    art10, art3 = bundle.articles
    assert art10.publication_eligibility == "QUARANTINED_REVIEW_REQUIRED"
    assert art3.review_required is True
    assert art3.publication_eligibility == "QUARANTINED_REVIEW_REQUIRED"
    assert "UNEXPECTED_ARTICLE_BOUNDARY" in art3.review_reasons
    assert any("conflicts with heading" in r.diagnostic_summary for r in bundle.review_queue)
    assert any(r.segment_id == "article:3" for r in bundle.review_queue)


def test_f06_html_measured_fidelity_validation_and_threshold(tmp_path: Path) -> None:
    clean_html = (
        "<!DOCTYPE html><html><body><main>"
        "<section class='law-article' data-article='1'><h2>Article 1</h2><p>Clean body.</p></section>"
        "</main></body></html>"
    ).encode("utf-8")

    # Direct: 0.90 triggers LOW_EXTRACTION_FIDELITY; 0.95 passes; None stays unknown
    low = extract_html_bytes(
        clean_html,
        source_id="SRC_F06_LOW",
        document_id="DOC_F06",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.GOV_AUTOMATED_TLS_VERIFIED,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        measured_fidelity_score=0.90,
    )
    assert low.extraction_fidelity_score_summary == 0.90
    assert low.articles[0].extraction_fidelity_score == 0.90
    assert low.requires_human_review is True
    assert low.articles[0].publication_eligibility == "QUARANTINED_REVIEW_REQUIRED"
    assert any(d.code == "LOW_EXTRACTION_FIDELITY" for d in low.diagnostics)
    assert any("LOW_EXTRACTION_FIDELITY" in r.diagnostic_codes for r in low.review_queue)

    exact = extract_html_bytes(
        clean_html,
        source_id="SRC_F06_EXACT",
        document_id="DOC_F06",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.GOV_AUTOMATED_TLS_VERIFIED,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        measured_fidelity_score=0.95,
    )
    assert exact.extraction_fidelity_score_summary == 0.95
    assert exact.requires_human_review is False

    unknown = extract_html_bytes(
        clean_html,
        source_id="SRC_F06_NONE",
        document_id="DOC_F06",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.GOV_AUTOMATED_TLS_VERIFIED,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    assert unknown.extraction_fidelity_score_summary is None
    assert unknown.articles[0].extraction_fidelity_score is None

    for bad_score in (-1.0, 1.01, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="measured_fidelity_score"):
            extract_html_bytes(
                clean_html,
                source_id="SRC_F06_BAD",
                document_id="DOC_F06",
                language="en",
                is_authoritative=False,
                authenticity_tier=AuthenticityTier.GOV_AUTOMATED_TLS_VERIFIED,
                redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
                measured_fidelity_score=bad_score,  # type: ignore[arg-type]
            )

    # Staged HTML entry point enforces identical propagation and validation
    from datetime import datetime, timezone

    from uae_lexagent.corpus.acquisition import ingest_local
    from uae_lexagent.corpus.extractor import extract_from_staged_source
    from uae_lexagent.models import CorroborationType, ManualAttestation

    raw_file = tmp_path / "f06.html"
    raw_file.write_bytes(clean_html)
    att = ManualAttestation(
        attestation_id="att-f06",
        source_id="STAGED_F06",
        document_id="DOC_STAGED_F06",
        captured_sha256=hashlib.sha256(clean_html).hexdigest(),
        operator_id="op-1",
        acquired_at_utc=datetime.now(timezone.utc),
        claimed_source_url="https://uaelegislation.gov.ae/en/legislations/1541",
        portal_navigation_steps="Captured HTML DOM directly from portal.",
        capture_evidence_ref="evidence/f06.png",
        independent_cross_check_ref="none",
        independent_cross_check_passed=False,
        corroboration_type=CorroborationType.NONE_OPERATOR_ONLY,
    )
    staged_root = tmp_path / "staging"
    ingest_local(
        raw_file,
        att,
        "DOC_STAGED_F06",
        "en",
        "MOHRE",
        False,
        staged_root,
        artifact_type="raw_html",
    )
    staged_low = extract_from_staged_source(staged_root, "STAGED_F06", measured_fidelity_score=0.90)
    assert staged_low.extraction_fidelity_score_summary == 0.90
    assert staged_low.requires_human_review is True
    assert any(d.code == "LOW_EXTRACTION_FIDELITY" for d in staged_low.diagnostics)
    with pytest.raises(ValueError, match="measured_fidelity_score"):
        extract_from_staged_source(staged_root, "STAGED_F06", measured_fidelity_score=-1.0)


def test_f10_f11_persistence_checksums_sidecar_reconciliation_and_no_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queued_html = (
        "<!DOCTYPE html><html><body><main>"
        "<section class='law-article' data-article='1'><h2>Article 1</h2><ul><li>Item</li></ul></section>"
        "</main></body></html>"
    ).encode("utf-8")
    clean_html = (
        "<!DOCTYPE html><html><body><main>"
        "<section class='law-article' data-article='1'><h2>Article 1</h2><p>Clean item.</p></section>"
        "</main></body></html>"
    ).encode("utf-8")

    queued_bundle = extract_html_bytes(
        queued_html,
        source_id="SRC_F10_Q",
        document_id="DOC_F10_Q",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    # F-11: Stale canonical checksum rejected before write
    tampered = queued_bundle.model_copy(update={"title": "Tampered Title"})
    with pytest.raises(SnapshotIntegrityError, match="canonical_output_sha256"):
        persist_extraction(tmp_path, tampered)

    # F-10: Failure during bundle rename leaves no orphaned review sidecar
    real_replace = __import__("os").replace
    call_count = {"n": 0}

    def _fail_second_replace(src: object, dst: object) -> None:
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise OSError("Simulated bundle rename failure after review write")
        real_replace(src, dst)

    monkeypatch.setattr("os.replace", _fail_second_replace)
    with pytest.raises(OSError, match="Simulated bundle rename failure"):
        persist_extraction(tmp_path, queued_bundle)
    monkeypatch.undo()
    assert not (tmp_path / "review_queue" / "SRC_F10_Q.review.json").exists()
    assert list((tmp_path / "extracted").glob("*.extraction.json")) == []

    # Normal persist + sidecar deletion + retry reconciliation under lock
    bundle_path = persist_extraction(tmp_path, queued_bundle)
    review_path = tmp_path / "review_queue" / "SRC_F10_Q.review.json"
    assert bundle_path.exists() and review_path.exists()
    review_path.unlink()
    assert not review_path.exists()
    persist_extraction(tmp_path, queued_bundle)
    assert review_path.exists()

    # Different content for same source_id must NOT overwrite accepted evidence
    different_bundle = extract_html_bytes(
        clean_html,
        source_id="SRC_F10_Q",
        document_id="DOC_F10_Q",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    with pytest.raises(SnapshotIntegrityError, match="already accepted"):
        persist_extraction(tmp_path, different_bundle)

    # Empty-queue bundle cleans stale sidecar file left on disk
    clean_bundle = extract_html_bytes(
        clean_html,
        source_id="SRC_F10_CLEAN",
        document_id="DOC_F10_CLEAN",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    stale_sidecar = tmp_path / "review_queue" / "SRC_F10_CLEAN.review.json"
    stale_sidecar.write_text('[{"stale": true}]', encoding="utf-8")
    persist_extraction(tmp_path, clean_bundle)
    assert not stale_sidecar.exists()


def test_f12_historical_provenance_requires_bound_evidence_and_keeps_claims_unresolved(
    tmp_path: Path,
) -> None:
    from uae_lexagent.corpus.extractor import HistoricalSourceEvidence

    # Caller-supplied gazette_712_2021_original on consolidated bytes without evidence stays unverified & quarantined
    unverified_claim = extract_html_bytes(
        _SAMPLE_AR_STATUTE_HTML,
        source_id="SRC_F12_UNVERIFIED",
        document_id="DOC_F12_UNVERIFIED",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        historical_edition="gazette_712_2021_original",
    )
    assert unverified_claim.requested_historical_edition == "gazette_712_2021_original"
    assert unverified_claim.verified_historical_lineage is False
    assert unverified_claim.historical_provenance_status == "unverified_claimed_edition"
    assert unverified_claim.requires_human_review is True
    assert any(d.code == "UNVERIFIED_HISTORICAL_LINEAGE" for d in unverified_claim.diagnostics)
    assert all(
        a.publication_eligibility == "QUARANTINED_REVIEW_REQUIRED"
        for a in unverified_claim.articles
    )
    persist_extraction(tmp_path, unverified_claim)
    assert report_gazette_712_blocker(tmp_path).acquired is False

    # Synthetic historical controls never satisfy official Gazette 712 blocker
    syn_hist = extract_html_bytes(
        _SAMPLE_AR_STATUTE_HTML,
        source_id="SYNTHETIC_TEST_ONLY_G712",
        document_id="SYNTHETIC_TEST_ONLY_DOC_G712",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        historical_edition="gazette_712_2021_original",
        allow_synthetic=True,
    )
    assert syn_hist.historical_provenance_status == "synthetic_test_only"
    assert syn_hist.verified_historical_lineage is False

    # A historical claim must match the exact identity and bytes, even while unresolved.
    hist_bytes = _SAMPLE_AR_STATUTE_HTML.replace(b"(6)", b"(6) historical")
    hist_sha = hashlib.sha256(hist_bytes).hexdigest()
    mismatched_ev = HistoricalSourceEvidence(
        source_id="SRC_F12_REAL",
        document_id="DOC_F12_REAL",
        snapshot_sha256="a" * 64,
        attestation_id="att-g712-1",
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        evidence_ref="gazette/712/page4.pdf",
    )
    with pytest.raises(SnapshotIntegrityError, match="HistoricalSourceEvidence"):
        extract_html_bytes(
            hist_bytes,
            source_id="SRC_F12_REAL",
            document_id="DOC_F12_REAL",
            language="ar",
            is_authoritative=True,
            authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
            redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
            historical_edition="gazette_712_2021_original",
            historical_evidence=mismatched_ev,
        )

    bound_claim = HistoricalSourceEvidence(
        source_id="SRC_F12_REAL",
        document_id="DOC_F12_REAL",
        snapshot_sha256=hist_sha,
        attestation_id="att-g712-1",
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        evidence_ref="gazette/712/page4.pdf",
    )
    claimed_hist = extract_html_bytes(
        hist_bytes,
        source_id="SRC_F12_REAL",
        document_id="DOC_F12_REAL",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        historical_edition="gazette_712_2021_original",
        historical_evidence=bound_claim,
    )
    assert claimed_hist.verified_historical_lineage is False
    assert claimed_hist.historical_provenance_status == "unverified_claimed_edition"
    assert claimed_hist.historical_evidence_source_id == "SRC_F12_REAL"
    assert claimed_hist.historical_evidence_snapshot_sha256 == hist_sha
    assert claimed_hist.requires_human_review is True

    claim_stage = tmp_path / "matching-claim"
    persist_extraction(claim_stage, claimed_hist)
    assert report_gazette_712_blocker(claim_stage).acquired is False


def _extract_html_fixture(markup: str) -> ExtractionBundle:
    return extract_html_bytes(
        f"<main>{markup}</main>".encode("utf-8"),
        source_id="SYNTHETIC_TEST_ONLY_HANDOFF",
        document_id="SYNTHETIC_TEST_ONLY_HANDOFF_DOC",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        allow_synthetic=True,
    )


def test_visible_dom_segments_exclude_comments_and_keep_headings_and_wrapped_subclauses() -> None:
    bundle = _extract_html_fixture(
        '<section data-article="1"><h2>Article 1</h2>'
        "<p>shall <!-- editorial marker -->not apply.</p>"
        "<h3>Exceptions for apprentices</h3>"
        '<ol start="8"><li>Before<div><section><ol><li data-subclause="(أ)">'
        "First subclause.</li><li><p>(b) Second subclause.</p></li></ol></section></div>After.</li></ol>"
        "<p>Ends on 2024-08-31.</p></section>"
    )
    article = bundle.articles[0]
    assert article.text == (
        "shall not apply.\nExceptions for apprentices\nBefore\n"
        "First subclause.\n(b) Second subclause.\nAfter.\nEnds on 2024-08-31."
    )
    assert [
        (c.clause_number, c.subclause_number, c.text) for c in article.clauses if c.clause_number
    ] == [
        ("8", None, "Before"),
        ("8", "أ", "First subclause."),
        ("8", "b", "(b) Second subclause."),
        ("8", None, "After."),
    ]
    assert not bundle.requires_human_review

    heading_layout = _extract_html_fixture(
        "<h2>Article 1</h2><p>General rule.</p><h3>Exceptions</h3><p>No deduction applies.</p>"
    )
    assert heading_layout.articles[0].text == "General rule.\nExceptions\nNo deduction applies."
    assert not heading_layout.requires_human_review


@pytest.mark.parametrize(
    ("opener", "closer", "quarantined"),
    [
        ("<blockquote>", "</blockquote>", False),
        ("<div><blockquote><section>", "</section></blockquote></div>", False),
        ("<details><div>", "</div></details>", True),
    ],
)
def test_explicit_boundaries_inside_wrappers_keep_their_own_text(
    opener: str, closer: str, quarantined: bool
) -> None:
    bundle = _extract_html_fixture(
        "<h2>Article 1</h2><p>One.</p>"
        + opener
        + '<section data-article="2"><p>Article two text.</p></section>'
        + closer
        + "<h2>Article 3</h2><p>Three.</p>"
    )
    assert [(a.article_number, a.text) for a in bundle.articles] == [
        ("1", "One."),
        ("2", "Article two text."),
        ("3", "Three."),
    ]
    assert len({a.source_locator for a in bundle.articles}) == 3
    assert bundle.requires_human_review is quarantined

    malformed = _extract_html_fixture(
        '<h2>Article 1</h2><p>One.</p><blockquote><section data-article="terms">'
        "<p>Unresolved provision.</p></section></blockquote><h2>Article 3</h2><p>Three.</p>"
    )
    assert [(a.article_number, a.text) for a in malformed.articles] == [
        ("1", "One."),
        ("3", "Three."),
    ]
    assert any(d.code == "INVALID_ARTICLE_IDENTIFIER" for d in malformed.diagnostics)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("(۱۲)(٢)(a)", "12(2)(a)"),
        ("51(۲) bis", "51(2) bis"),
        ("١٢ مكرر (۲)", "12 مكرر (2)"),
        ("12 ter", "12 ter"),
        ("(12", None),
        ("12)", None),
        ("(١٢))", None),
        ("12 bis ter", None),
        ("12 bis(2) quater", None),
        ("0", None),
        ("12(1)(2)(3)", None),
    ],
)
def test_statutory_identifier_grammar(raw: str, expected: str | None) -> None:
    assert parse_article_identifier(raw) == expected


def test_conflicting_or_invalid_clause_and_article_metadata_are_quarantined() -> None:
    bundle = _extract_html_fixture(
        '<section data-article="1"><h2>Article (1</h2>'
        '<ol><li data-clause="terms">Invalid label.</li>'
        '<li data-clause="(۲)">(3) Disputed label.</li></ol>'
        '<p data-clause="terms">Invalid paragraph label.</p></section>'
    )
    article = bundle.articles[0]
    assert [c.clause_number for c in article.clauses] == [None, "2", None]
    assert [c.text for c in article.clauses] == [
        "Invalid label.",
        "(3) Disputed label.",
        "Invalid paragraph label.",
    ]
    assert article.review_required
    assert {"AMBIGUOUS_ARTICLE_STRUCTURE", "INVALID_CLAUSE_IDENTIFIER"} <= set(
        article.review_reasons
    )
    assert sum(d.code == "INVALID_CLAUSE_IDENTIFIER" for d in bundle.diagnostics) == 3


def test_persist_retry_reconfirms_review_directory_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uae_lexagent.corpus import extractor

    bundle = _extract_html_fixture('<section data-article="1"><ul><li>Item</li></ul></section>')
    seen = []
    review_failure = True

    def sync(path: Path) -> None:
        seen.append(path)
        if path.name == "review_queue" and review_failure:
            raise OSError("review directory sync failed")

    monkeypatch.setattr(extractor, "_sync_directory", sync)
    for _ in range(2):
        with pytest.raises(OSError, match="review directory sync failed"):
            persist_extraction(tmp_path, bundle)
    (accepted_file,) = (tmp_path / "extracted").glob("*.json")
    accepted_bytes = accepted_file.read_bytes()

    review_failure = False
    seen.clear()
    assert persist_extraction(tmp_path, bundle) == accepted_file
    assert seen == [tmp_path / "review_queue", tmp_path / "extracted", tmp_path]
    assert accepted_file.read_bytes() == accepted_bytes


def test_persist_legacy_bundle_checksum_and_schema_policy(tmp_path: Path) -> None:
    # Generated by the committed 3c74f0e extractor using its version 1 serializer and checksum.
    fixture = Path(__file__).with_name("fixtures") / "extraction_intermediate_v1.json"
    legacy_bytes = fixture.read_bytes()
    old = json.loads(legacy_bytes)
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    legacy_path = extracted / f"{old['source_id']}.{old['snapshot_sha256'][:12]}.extraction.json"
    legacy_path.write_bytes(legacy_bytes)

    unrelated = _extract_html_fixture("<h2>Article 1</h2><p>Other snapshot.</p>")
    current_path = persist_extraction(tmp_path, unrelated)
    assert current_path.is_file()
    assert legacy_path.read_bytes() == legacy_bytes
    current_bytes = current_path.read_bytes()
    current_payload = json.loads(current_bytes)
    current_payload.pop("title")
    current_path.write_text(json.dumps(current_payload), encoding="utf-8")
    with pytest.raises(
        SnapshotIntegrityError, match="Persisted extraction canonical_output_sha256"
    ):
        persist_extraction(tmp_path, unrelated)
    current_path.write_bytes(current_bytes)

    same_source = extract_html_bytes(
        b"<main><h2>Article 1</h2><p>Synthetic legacy extraction.</p></main>",
        source_id=old["source_id"],
        document_id=old["document_id"],
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        allow_synthetic=True,
    )
    assert same_source.snapshot_sha256 == old["snapshot_sha256"]
    with pytest.raises(SnapshotIntegrityError, match="valid legacy extraction"):
        persist_extraction(tmp_path, same_source)
    assert persist_extraction(tmp_path / "fresh", same_source).is_file()

    legacy_path.write_text(json.dumps({**old, "title": "Changed"}), encoding="utf-8")
    with pytest.raises(
        SnapshotIntegrityError, match="Legacy extraction canonical_output_sha256 mismatch"
    ):
        persist_extraction(tmp_path, unrelated)

    legacy_path.write_text(json.dumps({**old, "schema_version": "future"}), encoding="utf-8")
    with pytest.raises(SnapshotIntegrityError, match="Unsupported persisted extraction schema"):
        persist_extraction(tmp_path, unrelated)
