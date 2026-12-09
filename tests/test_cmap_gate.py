"""Adversarial and positive tests for PDF CMap corruption detection and review quarantine (T-04)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pymupdf
import pytest

from uae_lexagent.corpus.extractor import (
    EXTRACTION_FIDELITY_THRESHOLD,
    ExtractionBundle,
    ExtractionError,
    extract_from_snapshot,
    extract_pdf_bytes,
    persist_extraction,
)
from uae_lexagent.corpus.storage import store_snapshot
from uae_lexagent.models import (
    AuthenticityTier,
    LegalSource,
    RedistributionClearance,
)


def _make_pdf_bytes(
    pages_text: list[str],
    *,
    add_image_page: bool = False,
    two_column_overlapping: bool = False,
) -> bytes:
    """Create a deterministic genuine PDF binary in memory via PyMuPDF."""
    doc = pymupdf.open()
    for text in pages_text:
        page = doc.new_page()
        if two_column_overlapping:
            # Deliberately insert interleaved columns at identical Y coordinates out of order
            page.insert_text((320, 72), "Column B fragment", fontsize=11)
            page.insert_text((50, 72), "Column A fragment", fontsize=11)
            page.insert_text((320, 90), "Column B line 2", fontsize=11)
            page.insert_text((50, 90), "Column A line 2", fontsize=11)
        elif text:
            # Use built-in font for ASCII or Unicode text insertion
            page.insert_text((50, 72), text, fontsize=11)
    if add_image_page:
        page = doc.new_page()
        # Draw vector rectangle + raster pixmap with ZERO text layer (OCR-required page)
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), False)
        pix.set_rect(pix.irect, (200, 200, 200))
        page.insert_image(pymupdf.Rect(50, 50, 250, 250), pixmap=pix)
    return doc.tobytes()


def _make_corrupted_arabic_cmap_pdf() -> bytes:
    """Construct a real PDF with a broken ToUnicode CMap mapping glyphs to U+FFFD and PUA."""
    raw_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n"
        b"4 0 obj << /Type /Font /Subtype /Type0 /BaseFont /CorruptArabic "
        b"/Encoding /Identity-H /DescendantFonts [6 0 R] /ToUnicode 7 0 R >> endobj\n"
        b"6 0 obj << /Type /Font /Subtype /CIDFontType2 /BaseFont /CorruptArabic "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
        b"/FontDescriptor 8 0 R >> endobj\n"
        b"8 0 obj << /Type /FontDescriptor /FontName /CorruptArabic /Flags 4 "
        b"/FontBBox [0 0 1000 1000] /ItalicAngle 0 /Ascent 800 /Descent -200 /CapHeight 700 /StemV 80 >> endobj\n"
    )
    tounicode = (
        b"/CIDInit /ProcSet findresource begin\n"
        b"12 dict begin\n"
        b"begincmap\n"
        b"/CMapType 2 def\n"
        b"1 begincodespacerange <0000> <FFFF> endcodespacerange\n"
        b"3 beginbfchar\n"
        b"<0001> <FFFD>\n"
        b"<0002> <E001>\n"
        b"<0003> <FE8E>\n"
        b"endbfchar\n"
        b"endcmap\n"
        b"CMapName currentdict /CMap defineresource pop\n"
        b"end end\n"
    )
    stream_7 = (
        f"7 0 obj << /Length {len(tounicode)} >> stream\n".encode("ascii")
        + tounicode
        + b"endstream endobj\n"
    )
    content = b"BT /F1 12 Tf 72 720 Td <000100020003> Tj ET\n"
    stream_5 = (
        f"5 0 obj << /Length {len(content)} >> stream\n".encode("ascii")
        + content
        + b"endstream endobj\n"
    )
    body = raw_pdf + stream_5 + stream_7
    xref = (
        b"xref\n0 9\n0000000000 65535 f \n"
        + b"0000000010 00000 n \n" * 8
        + b"trailer << /Size 9 /Root 1 0 R >>\nstartxref\n0\n%%EOF\n"
    )
    return body + xref


def test_clean_english_and_bilingual_pdf_no_false_positive_cmap() -> None:
    en_pdf = _make_pdf_bytes(
        [
            "Article 1: Definitions. In the application of this Decree-Law, Worker means natural person.",
            "Article 51(2): Expatriate worker completing 1 year receives end-of-service gratuity.",
        ]
    )
    bundle = extract_pdf_bytes(
        en_pdf,
        source_id="TEST_CLEAN_EN_PDF",
        document_id="TEST_DOC_EN",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        allow_synthetic=True,
    )
    assert bundle.cmap_corruption_detected is False
    assert bundle.cmap_suspicion_detected is False
    assert bundle.ocr_required is False
    # Clean PDF still preserves review_status='pending_human_review' or UNREVIEWED_STAGED until RV-03 review,
    # NEVER auto-VERIFIED_PUBLISHABLE, but must NOT trigger false CMap corruption!
    assert not any(d.code.startswith("CMAP_") for d in bundle.diagnostics)


def test_corrupted_cmap_pdf_triggers_direct_corruption_and_quarantine() -> None:
    corrupt_pdf = _make_corrupted_arabic_cmap_pdf()
    bundle = extract_pdf_bytes(
        corrupt_pdf,
        source_id="TEST_CORRUPT_AR_PDF",
        document_id="TEST_DOC_CORRUPT",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        allow_synthetic=True,
    )
    assert bundle.cmap_corruption_detected is True
    assert bundle.requires_human_review is True
    assert len(bundle.review_queue) >= 1
    assert any(
        d.code in {"CMAP_REPLACEMENT_CHAR", "CMAP_PUA_GLYPH"}
        and d.detection_basis == "direct_observation"
        for d in bundle.diagnostics
    )
    for item in bundle.review_queue:
        assert item.review_status == "pending_human_review"
        assert item.quarantined_publication_state == "BLOCKED_LEGAL_TOPIC"
        assert item.snapshot_sha256 == hashlib.sha256(corrupt_pdf).hexdigest()


def test_clean_arabic_page_analysis_false_positive_control() -> None:
    from uae_lexagent.corpus.extractor import analyze_pdf_page_cmap

    clean_arabic = (
        "المادة (51): يستحق العامل الأجنبي الذي يعمل وفق نمط العمل بالدوام الكامل، "
        "والذي أكمل سنة أو أكثر في الخدمة المستمرة مكافأة نهاية الخدمة عند انتهاء خدمته."
    )
    corrupt, suspect, ocr_req, diags = analyze_pdf_page_cmap(1, clean_arabic, language="ar")
    assert corrupt is False
    assert suspect is False
    assert ocr_req is False
    assert diags == []


def test_bilingual_page_analysis_false_positive_control() -> None:
    from uae_lexagent.corpus.extractor import analyze_pdf_page_cmap

    bilingual = (
        "Article (51) المادة (51): يستحق العامل الأجنبي مكافأة نهاية الخدمة "
        "Expatriate worker severance gratuity under UAE Labour Law FDL 33/2021."
    )
    corrupt, suspect, ocr_req, diags = analyze_pdf_page_cmap(1, bilingual, language="ar")
    assert corrupt is False
    assert suspect is False
    assert ocr_req is False
    assert diags == []


def test_scanned_image_pdf_triggers_ocr_required_and_never_pretends_ocr_ran() -> None:
    scanned_pdf = _make_pdf_bytes([], add_image_page=True)
    bundle = extract_pdf_bytes(
        scanned_pdf,
        source_id="TEST_SCANNED_PDF",
        document_id="TEST_DOC_SCAN",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        allow_synthetic=True,
    )
    assert bundle.ocr_required is True
    assert bundle.requires_human_review is True
    assert len(bundle.review_queue) >= 1
    assert any(d.code == "OCR_REQUIRED" for d in bundle.diagnostics)
    assert bundle.extraction_fidelity_score_summary is None


def test_ocr_used_output_is_always_quarantined_and_never_publishable() -> None:
    scanned_pdf = _make_pdf_bytes([], add_image_page=True)
    bundle = extract_pdf_bytes(
        scanned_pdf,
        source_id="TEST_OCR_OUTPUT_PDF",
        document_id="TEST_DOC_OCR",
        language="ar",
        is_authoritative=True,
        authenticity_tier=AuthenticityTier.GOV_INDEPENDENTLY_CORROBORATED,
        redistribution_clearance=RedistributionClearance.VERIFIED_PUBLIC_LAW,
        ocr_text_override={1: "المادة 1: نص مستخرج عبر التعرف الضوئي"},
        allow_synthetic=True,
    )
    assert bundle.extraction_method == "ocr"
    assert bundle.requires_human_review is True
    assert any(d.code == "OCR_USED_REVIEW_REQUIRED" for d in bundle.diagnostics)
    assert all(
        art.publication_eligibility == "QUARANTINED_REVIEW_REQUIRED" for art in bundle.articles
    )


def test_below_threshold_fidelity_triggers_review_quarantine() -> None:
    clean_pdf = _make_pdf_bytes(["Article 1: Sample text."])
    bundle = extract_pdf_bytes(
        clean_pdf,
        source_id="TEST_LOW_FIDELITY",
        document_id="TEST_DOC_FID",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.GOV_AUTOMATED_TLS_VERIFIED,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        measured_fidelity_score=EXTRACTION_FIDELITY_THRESHOLD - 0.01,
        allow_synthetic=True,
    )
    assert bundle.requires_human_review is True
    assert any(d.code == "LOW_EXTRACTION_FIDELITY" for d in bundle.diagnostics)


def test_malformed_or_truncated_pdf_rejected_safely() -> None:
    truncated = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\n"
    with pytest.raises(ExtractionError, match="PDF"):
        extract_pdf_bytes(
            truncated,
            source_id="TEST_TRUNCATED_PDF",
            document_id="TEST_DOC_TRUNC",
            language="ar",
            is_authoritative=True,
            authenticity_tier=AuthenticityTier.LEGACY_UNATTESTED,
            redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
            allow_synthetic=True,
        )


def test_staging_extraction_preserves_authenticity_and_rejects_production_dir(
    tmp_path: Path,
) -> None:
    corrupt_pdf = _make_corrupted_arabic_cmap_pdf()
    target, digest = store_snapshot(corrupt_pdf, tmp_path, ext="pdf")
    source = LegalSource(
        source_id="STAGED_CORRUPT_SRC",
        document_id="STAGED_CORRUPT_DOC",
        language="ar",
        publisher="UAE Official Portal",
        source_url="https://uaelegislation.gov.ae/ar/constitution/modifications/1297/download",
        local_path=target.relative_to(tmp_path.resolve()).as_posix(),
        retrieved_at="2026-11-26T10:00:00Z",
        sha256=digest,
        page_count=1,
        is_authoritative=True,
        artifact_type="raw_pdf",
        source_role="archival_reference",
        extraction_method="manual",
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        attestation_id="attest-corrupt-1",
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
    )
    bundle = extract_from_snapshot(source, tmp_path)
    assert isinstance(bundle, ExtractionBundle)
    # Must NEVER upgrade authenticity_tier or redistribution_clearance!
    assert bundle.authenticity_tier is AuthenticityTier.OPERATOR_ATTESTED_ONLY
    assert bundle.redistribution_clearance is RedistributionClearance.PENDING_REVIEW
    assert bundle.cmap_corruption_detected is True
    out_path = persist_extraction(tmp_path, bundle)
    assert out_path.exists()
    assert (tmp_path / "review_queue" / f"{source.source_id}.review.json").exists()


def test_two_column_pdf_reading_order_and_mojibake_suspicion() -> None:
    from uae_lexagent.corpus.extractor import analyze_pdf_page_cmap

    # 1. Multi-column overlapping PDF triggers heuristic reading order suspicion
    col_pdf = _make_pdf_bytes(["dummy"], two_column_overlapping=True)
    bundle = extract_pdf_bytes(
        col_pdf,
        source_id="TEST_TWO_COL_PDF",
        document_id="TEST_DOC_COL",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        allow_synthetic=True,
    )
    assert bundle.cmap_suspicion_detected is True
    assert bundle.requires_human_review is True
    assert any(
        d.code == "CMAP_UNSUPPORTED_READING_ORDER" and d.detection_basis == "heuristic_suspicion"
        for d in bundle.diagnostics
    )

    # 2. Latin-1 mojibake ratio on Arabic document triggers heuristic suspicion
    corrupt, suspect, ocr_req, diags = analyze_pdf_page_cmap(
        1, "ÃÏÓãÈÑ ÃÏÓãÈÑ ÃÏÓãÈÑ", language="ar"
    )
    assert corrupt is False
    assert suspect is True
    assert ocr_req is False
    assert any(d.code == "CMAP_ABNORMAL_CHAR_DISTRIBUTION" for d in diags)

    # 3. Clean multi-page PDF preserves page boundaries and leaves fidelity score None (never invented)
    multi_pdf = _make_pdf_bytes(
        [
            "Article 1: Definitions of the Federal Decree-Law.",
            "Article 2: Objectives of the legislation.",
        ]
    )
    multi_bundle = extract_pdf_bytes(
        multi_pdf,
        source_id="TEST_MULTIPAGE_PDF",
        document_id="TEST_DOC_MULTI",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.GOV_AUTOMATED_TLS_VERIFIED,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        allow_synthetic=True,
    )
    assert len(multi_bundle.pages) == 2
    assert multi_bundle.pages[0].page_number == 1
    assert multi_bundle.pages[1].page_number == 2
    assert [a.article_number for a in multi_bundle.articles] == ["1", "2"]
    assert multi_bundle.articles[0].page_start == 1
    assert multi_bundle.articles[1].page_start == 2
    assert multi_bundle.articles[0].extraction_fidelity_score is None


def _make_inline_image_pdf_bytes() -> bytes:
    """Build a valid PDF with a displayed inline image (BI ... ID ... EI) and zero XRef images."""
    stream = b"q 100 0 0 100 10 10 cm\nBI /W 1 /H 1 /CS /G /BPC 8 ID \x80 EI Q\n"
    raw = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R >> endobj\n"
        + f"4 0 obj << /Length {len(stream)} >> stream\n".encode("ascii")
        + stream
        + b"endstream endobj\n"
        b"xref\n0 5\n0000000000 65535 f \n"
        b"0000000010 00000 n \n"
        b"0000000060 00000 n \n"
        b"0000000117 00000 n \n"
        b"0000000202 00000 n \n"
        b"trailer << /Size 5 /Root 1 0 R >>\nstartxref\n310\n%%EOF\n"
    )
    return raw


def test_f01_multipage_pdf_preserves_continuation_negations_money_and_page_ranges() -> None:
    two_page_pdf = _make_pdf_bytes(
        [
            "Article 1\nThe employer shall",
            "not deduct AED 1,500.50.\nArticle 2\nSubsequent text.",
        ]
    )
    b2 = extract_pdf_bytes(
        two_page_pdf,
        source_id="TEST_F01_2P",
        document_id="DOC_F01_2P",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        allow_synthetic=True,
    )
    assert [(a.article_number, a.page_start, a.page_end) for a in b2.articles] == [
        ("1", 1, 2),
        ("2", 2, 2),
    ]
    assert b2.articles[0].text == "The employer shall\nnot deduct AED 1,500.50."
    assert b2.articles[1].text == "Subsequent text."

    three_page_pdf = _make_pdf_bytes(
        [
            "Article 51(2)\nAn expatriate worker who completes",
            "one year of continuous service shall not",
            "forfeit AED 21,000.00 accrued gratuity.\nArticle 52\nFinal settlement.",
        ]
    )
    b3 = extract_pdf_bytes(
        three_page_pdf,
        source_id="TEST_F01_3P",
        document_id="DOC_F01_3P",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        allow_synthetic=True,
    )
    assert [(a.article_number, a.page_start, a.page_end) for a in b3.articles] == [
        ("51(2)", 1, 3),
        ("52", 3, 3),
    ]
    assert b3.articles[0].text == (
        "An expatriate worker who completes\n"
        "one year of continuous service shall not\n"
        "forfeit AED 21,000.00 accrued gratuity."
    )

    # Orphaned leading text, empty article, duplicate ID, and ambiguous heading all diagnosed
    defect_pdf = _make_pdf_bytes(
        [
            "Orphaned preamble before any article.\nArticle (terms)\nUnresolved text under bad heading.\nArticle 5\nArticle 5\nReal body."
        ]
    )
    bd = extract_pdf_bytes(
        defect_pdf,
        source_id="TEST_F01_DEFECTS",
        document_id="DOC_F01_DEFECTS",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        allow_synthetic=True,
    )
    codes = {d.code for d in bd.diagnostics}
    assert "UNEXPECTED_ARTICLE_BOUNDARY" in codes
    assert "INVALID_ARTICLE_IDENTIFIER" in codes
    assert "UNRESOLVED_CONTINUATION" in codes
    assert "EMPTY_ARTICLE_BODY" in codes
    assert "DUPLICATE_ARTICLE_ID" in codes
    assert bd.requires_human_review is True


def test_f04_f05_pdf_clause_heading_mixed_ocr_and_document_low_fidelity_coexistence() -> None:
    # Mixed embedded text on page 1 + scanned image with OCR override on page 2 + low fidelity score
    doc = pymupdf.open()
    p1 = doc.new_page()
    p1.insert_text((50, 72), "Article 51(2): Expatriate worker gratuity threshold.", fontsize=11)
    p2 = doc.new_page()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 80, 80), False)
    pix.set_rect(pix.irect, (120, 120, 120))
    p2.insert_image(pymupdf.Rect(50, 50, 200, 200), pixmap=pix)
    mixed_pdf = doc.tobytes()

    bundle = extract_pdf_bytes(
        mixed_pdf,
        source_id="TEST_F05_MIXED_OCR",
        document_id="DOC_F05_MIXED_OCR",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        measured_fidelity_score=0.80,
        ocr_text_override={2: "Article 53\nEnd-of-service payment within 14 days."},
        allow_synthetic=True,
    )
    assert [(a.article_number, a.extraction_method) for a in bundle.articles] == [
        ("51(2)", "pdf_text"),
        ("53", "ocr"),
    ]
    assert all(a.publication_eligibility == "QUARANTINED_REVIEW_REQUIRED" for a in bundle.articles)
    assert any(r.page_number == 2 and r.extraction_method == "ocr" for r in bundle.review_queue)
    assert any(
        r.source_locator == "pdf:document" and "LOW_EXTRACTION_FIDELITY" in r.diagnostic_codes
        for r in bundle.review_queue
    )


def test_f07_inline_image_ocr_detection_and_override_validation() -> None:
    inline_pdf = _make_inline_image_pdf_bytes()
    b_inline = extract_pdf_bytes(
        inline_pdf,
        source_id="TEST_F07_INLINE",
        document_id="DOC_F07_INLINE",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        allow_synthetic=True,
    )
    assert b_inline.pages[0].image_count >= 1
    assert b_inline.ocr_required is True
    assert b_inline.requires_human_review is True
    assert any(d.code == "OCR_REQUIRED" for d in b_inline.diagnostics)

    # Whitespace-only OCR override must NOT clear ocr_required
    b_blank = extract_pdf_bytes(
        inline_pdf,
        source_id="TEST_F07_BLANK_OCR",
        document_id="DOC_F07_BLANK_OCR",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        ocr_text_override={1: "   \n\t  "},
        allow_synthetic=True,
    )
    assert b_blank.ocr_required is True
    assert b_blank.extraction_method == "pdf_text"
    assert b_blank.requires_human_review is True
    assert any(d.code == "OCR_OVERRIDE_BLANK" for d in b_blank.diagnostics)

    # Invalid override page identifiers rejected
    for bad_page in (0, -1, 2):
        with pytest.raises(ExtractionError, match="OCR override"):
            extract_pdf_bytes(
                inline_pdf,
                source_id="TEST_F07_BAD_PAGE",
                document_id="DOC_F07_BAD_PAGE",
                language="en",
                is_authoritative=False,
                authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
                redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
                ocr_text_override={bad_page: "Article 1\nText"},
                allow_synthetic=True,
            )


def test_f08_cmap_excludes_bom_and_compat_ligatures_and_treats_contextual_as_suspicion() -> None:
    from uae_lexagent.corpus.extractor import analyze_pdf_page_cmap

    # 1. U+FEFF BOM on clean Arabic text must NOT trigger CMap corruption or suspicion
    corrupt, suspect, ocr_req, diags = analyze_pdf_page_cmap(
        1, "\ufeffالمادة (1): يسري هذا المرسوم بقانون على جميع العاملين.", language="ar"
    )
    assert corrupt is False
    assert suspect is False
    assert ocr_req is False
    assert diags == []

    # 2. Valid Arabic compatibility/honorific ligatures must NOT trigger definite CMap corruption
    corrupt_lig, suspect_lig, _, diags_lig = analyze_pdf_page_cmap(
        1, "﷽ ﷲ ﷺ ﷼ ﴿المادة 1﴾ ﻻ يجوز الإنهاء التعسفي", language="ar"
    )
    assert corrupt_lig is False
    assert suspect_lig is False
    assert diags_lig == []

    # 3. Contextual presentation forms alone indicate suspicion (not definite mapping corruption)
    corrupt_ctx, suspect_ctx, _, diags_ctx = analyze_pdf_page_cmap(
        1, "\ufe8e\ufedf\ufee3\ufe8e\ufea9\ufe94", language="ar"
    )
    assert corrupt_ctx is False
    assert suspect_ctx is True
    assert any(
        d.detection_basis == "heuristic_suspicion" and d.severity == "quarantine" for d in diags_ctx
    )


def _extract_pdf_fixture(
    content: bytes, *, overrides: dict[int, str] | None = None
) -> ExtractionBundle:
    return extract_pdf_bytes(
        content,
        source_id="SYNTHETIC_TEST_ONLY_HANDOFF_PDF",
        document_id="SYNTHETIC_TEST_ONLY_HANDOFF_PDF_DOC",
        language="en",
        is_authoritative=False,
        authenticity_tier=AuthenticityTier.OPERATOR_ATTESTED_ONLY,
        redistribution_clearance=RedistributionClearance.PENDING_REVIEW,
        allow_synthetic=True,
        ocr_text_override=overrides,
    )


def test_pdf_inline_suffix_and_explicit_title_preserve_article_text() -> None:
    with pymupdf.open() as document:
        document.new_page().insert_text((50, 72), "Article 1: The employer shall")
        page = document.new_page()
        page.insert_text((50, 72), "not deduct AED 1,500.50.")
        page.insert_text((50, 100), "Article 2 - Payment schedule", fontname="hebo")
        page.insert_text((50, 120), "Payment is due on 2024-08-31.")
        inline, titled = _extract_pdf_fixture(document.tobytes()).articles
    (unstyled,) = _extract_pdf_fixture(
        _make_pdf_bytes(["Article 1 - The employer shall", "not deduct AED 1,500.50."])
    ).articles
    assert unstyled.text == "The employer shall\nnot deduct AED 1,500.50."
    assert unstyled.review_required
    assert (inline.text, inline.article_title) == (
        "The employer shall\nnot deduct AED 1,500.50.",
        None,
    )
    assert (inline.page_start, inline.page_end) == (1, 2)
    assert inline.review_reasons == ("AMBIGUOUS_ARTICLE_HEADING_TEXT",)
    assert (titled.article_title, titled.text) == (
        "Payment schedule",
        "Payment is due on 2024-08-31.",
    )
    assert not titled.review_required


def test_pdf_page_diagnostic_is_shared_without_duplicate_review_work() -> None:
    scan = _make_pdf_bytes([], add_image_page=True)
    overrides = {1: "Article 1\nOne.\nArticle 2\nTwo."}
    bundle = _extract_pdf_fixture(scan, overrides=overrides)
    assert [a.extraction_method for a in bundle.articles] == ["ocr", "ocr"]
    assert all(a.review_reasons == ("OCR_USED_REVIEW_REQUIRED",) for a in bundle.articles)
    assert bundle.diagnostics == bundle.pages[0].diagnostics
    (item,) = bundle.review_queue
    assert item.page_number == 1 and item.segment_id is None and item.extraction_method == "ocr"
    assert (
        item.review_id == _extract_pdf_fixture(scan, overrides=overrides).review_queue[0].review_id
    )


def test_pdf_article_span_carries_unresolved_intermediate_page() -> None:
    with pymupdf.open() as document:
        document.new_page().insert_text((50, 72), "Article 1\nThe employer shall")
        document.new_page().draw_rect(pymupdf.Rect(30, 30, 100, 100))
        document.new_page().insert_text((50, 72), "not deduct AED 1,500.50.\nArticle 2\nNext.")
        bundle = _extract_pdf_fixture(document.tobytes())
    span, following = bundle.articles
    assert (span.page_start, span.page_end) == (1, 3)
    assert span.review_required and "OCR_REQUIRED" in span.review_reasons
    assert span.text == "The employer shall\nnot deduct AED 1,500.50."
    assert not following.review_required
    (page_item,) = bundle.review_queue
    assert page_item.page_number == 2 and page_item.diagnostic_codes == ("OCR_REQUIRED",)


@pytest.mark.parametrize("invisible", ["\u200b", "\ufeff\u2060", " \t\u200e\u0651"])
def test_ocr_override_respects_actual_usable_text(invisible: str) -> None:
    scan = _make_inline_image_pdf_bytes()
    missing = _extract_pdf_fixture(scan, overrides={1: invisible})
    assert missing.pages[0].ocr_required
    assert missing.extraction_method == "pdf_text"
    assert "OCR_OVERRIDE_BLANK" in {d.code for d in missing.pages[0].diagnostics}

    with_text = _extract_pdf_fixture(
        _make_pdf_bytes(["Article 1\nIntact text."]), overrides={1: invisible}
    )
    assert not with_text.pages[0].ocr_required
    assert with_text.articles[0].text == "Intact text."
    assert not with_text.requires_human_review
    assert any(d.code == "OCR_OVERRIDE_BLANK" for d in with_text.diagnostics)


@pytest.mark.parametrize(
    ("glyph", "code"),
    [
        ("\ue000", "CMAP_PUA_GLYPH"),
        ("\uf8ff", "CMAP_PUA_GLYPH"),
        ("\U000f0000", "CMAP_PUA_GLYPH"),
        ("\U000ffffd", "CMAP_PUA_GLYPH"),
        ("\U00100000", "CMAP_PUA_GLYPH"),
        ("\U0010fffd", "CMAP_PUA_GLYPH"),
        ("\ufdd0", "CMAP_NONCHARACTER"),
        ("\uffff", "CMAP_NONCHARACTER"),
        ("\ufffd", "CMAP_REPLACEMENT_CHAR"),
        ("\U000ffffe", "CMAP_NONCHARACTER"),
        ("\U0010ffff", "CMAP_NONCHARACTER"),
    ],
)
def test_pdf_unicode_observation_classifies_exact_ranges(glyph: str, code: str) -> None:
    from uae_lexagent.corpus.extractor import analyze_pdf_page_cmap

    corrupt, suspect, ocr_required, diagnostics = analyze_pdf_page_cmap(
        1, f"Article 1\nText. {glyph}", language="en"
    )
    assert not corrupt and suspect and not ocr_required
    assert [(d.code, d.detection_basis, d.severity) for d in diagnostics] == [
        (code, "direct_observation", "quarantine")
    ]
