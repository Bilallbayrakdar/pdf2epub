"""Automated quality and structural integrity verification for BookIR."""
from __future__ import annotations

from dataclasses import dataclass, field

from modules.book_ir import (
    BookIR,
    HeadingBlock,
    ParagraphBlock,
    StanzaBlock,
    TextRun,
)
from modules.ocr_backend import find_repetition_loop
from modules.pdf_ir_extract import _is_anomalous_word

# @start PDF-IR-VERIFY
MAX_CORRUPT_WORD_RATE = 0.02


class IrVerificationError(ValueError):
    """Raised when a BookIR fails strict integrity or quality checks."""


@dataclass
class IrQualityReport:
    corrupt_word_rate: float
    repetition_loops: int
    verse_line_num_breaks: int
    orphaned_footnotes: int
    broken_toc_links: int
    total_words: int
    total_sections: int
    total_footnotes: int
    warnings: list[str] = field(default_factory=list)


def _iter_runs_text(runs: list[TextRun]) -> str:
    return "".join(r.text for r in runs if not r.footnote_ref and not r.sup)


def verify_book_ir(ir: BookIR, *, strict: bool = True, check_ocr_loops: bool = True) -> IrQualityReport:
    """Audit BookIR for corrupt text, OCR loops, verse counter monotonicity, footnotes, and TOC."""
    total_words = 0
    bad_words = 0
    repetition_loops = 0
    verse_breaks = 0
    orphaned_fns = 0
    total_fns = 0
    warnings: list[str] = []

    section_ids = {s.id for s in ir.sections}
    broken_toc = sum(1 for t in ir.toc if t.section_id not in section_ids)
    if broken_toc:
        warnings.append(f"{broken_toc} TOC entries target missing section IDs")

    for sec in ir.sections:
        sec_chunks: list[str] = []
        ref_ids: set[str] = set()
        def_ids = {fn.id for fn in sec.footnotes}
        total_fns += len(sec.footnotes)

        prev_vnum: int | None = None
        for blk in sec.blocks:
            if isinstance(blk, HeadingBlock):
                sec_chunks.append(blk.text)
            elif isinstance(blk, ParagraphBlock):
                sec_chunks.append(_iter_runs_text(blk.runs))
                for r in blk.runs:
                    if r.footnote_ref:
                        ref_ids.add(r.footnote_ref)
            elif isinstance(blk, StanzaBlock):
                for vl in blk.lines:
                    if vl.line_num is not None:
                        if prev_vnum is not None and vl.line_num <= prev_vnum:
                            verse_breaks += 1
                        prev_vnum = vl.line_num
                    sec_chunks.append(_iter_runs_text(vl.runs))
                    for r in vl.runs:
                        if r.footnote_ref:
                            ref_ids.add(r.footnote_ref)

        for fn in sec.footnotes:
            sec_chunks.append(_iter_runs_text(fn.runs))

        unreferenced = def_ids - ref_ids
        dangling = ref_ids - def_ids
        if dangling:
            orphaned_fns += len(dangling)
            warnings.append(f"Section {sec.id}: {len(dangling)} dangling footnote refs")
        if unreferenced:
            warnings.append(f"Section {sec.id}: {len(unreferenced)} unreferenced footnotes")

        sec_text = "\n".join(sec_chunks)
        loop_snippet = find_repetition_loop(sec_text)
        if loop_snippet is not None:
            repetition_loops += 1
            warnings.append(
                f"Section {sec.id} ({sec.title}): repetition loop detected ({loop_snippet!r})"
            )

        for tok in sec_text.split():
            if any(c.isalpha() for c in tok):
                total_words += 1
                if _is_anomalous_word(tok):
                    bad_words += 1

    corrupt_rate = bad_words / max(1, total_words)
    if verse_breaks:
        warnings.append(f"{verse_breaks} non-monotonic verse line counter transitions")

    report = IrQualityReport(
        corrupt_word_rate=round(corrupt_rate, 5),
        repetition_loops=repetition_loops,
        verse_line_num_breaks=verse_breaks,
        orphaned_footnotes=orphaned_fns,
        broken_toc_links=broken_toc,
        total_words=total_words,
        total_sections=len(ir.sections),
        total_footnotes=total_fns,
        warnings=warnings,
    )

    if strict:
        failures: list[str] = []
        if check_ocr_loops and repetition_loops > 0:
            failures.append(f"repetition_loops={repetition_loops}")
        if broken_toc > 0:
            failures.append(f"broken_toc_links={broken_toc}")
        if orphaned_fns > 0:
            failures.append(f"orphaned_footnotes={orphaned_fns}")
        if corrupt_rate > MAX_CORRUPT_WORD_RATE:
            failures.append(f"corrupt_word_rate={corrupt_rate:.4f} > {MAX_CORRUPT_WORD_RATE}")
        if failures:
            detail = " | ".join(warnings[:5])
            raise IrVerificationError(
                "BookIR verification failed: " + ", ".join(failures) + (f" ({detail})" if detail else "")
            )
    return report
# @end PDF-IR-VERIFY
