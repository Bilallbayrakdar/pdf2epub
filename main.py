#!/usr/bin/env python3
"""Convert PDF books to verified, Xteink-safe EPUB 3 + EPUB 2 via structured BookIR."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from modules.book_ir import assemble_book_ir, export_markdown, load_ir, save_ir
from modules.epub_pack import build_epub_from_ir
from modules.ir_verify import verify_book_ir
from modules.ocr_backend import ocr_pages
from modules.pdf_ir_extract import classify_pdf, extract_page_geoms
from modules.pdf_layout import extract_book_layout


def _parse_pages(spec: str | None) -> list[int] | None:
    if not spec:
        return None
    pages: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            pages.extend(range(int(lo), int(hi) + 1))
        else:
            pages.append(int(part))
    return sorted(set(pages))


def _collect_pdfs(input_path: Path) -> list[Path]:
    if input_path.is_file():
        return [input_path]
    if input_path.is_dir():
        return sorted(input_path.glob("*.pdf"))
    raise FileNotFoundError(f"Input path not found: {input_path}")


def _process_pdf(pdf_path: Path, args: argparse.Namespace) -> Path:
    if args.cache_dir:
        work_dir = Path(args.cache_dir)
        epub_path = Path(args.output_path) if args.output_path else Path("output") / f"{pdf_path.stem}.epub"
        if epub_path.suffix.lower() != ".epub":
            epub_path = epub_path / f"{pdf_path.stem}.epub"
    elif args.output_path:
        out_arg = Path(args.output_path)
        if out_arg.suffix.lower() == ".epub":
            epub_path = out_arg
            legacy_hidden = out_arg.parent / f".{out_arg.stem}_work"
            visible_work = out_arg.parent / f"{out_arg.stem}_work"
            work_dir = legacy_hidden if legacy_hidden.exists() and not visible_work.exists() else visible_work
        else:
            work_dir = out_arg / pdf_path.stem
            epub_path = out_arg / f"{pdf_path.stem}.epub"
    else:
        work_dir = Path("output") / f"{pdf_path.stem}_work"
        epub_path = Path("output") / f"{pdf_path.stem}.epub"

    work_dir.mkdir(parents=True, exist_ok=True)
    page_indices = _parse_pages(args.pages)

    cls = classify_pdf(pdf_path, force_ocr=args.force_ocr, no_ocr=args.no_ocr)
    print(
        f"[{pdf_path.name}] mode={cls.mode} "
        f"(zero={cls.zero_text_ratio:.3f}, corrupt={cls.corrupt_word_ratio:.3f}, wide={cls.wide_glyph_ratio:.3f}) "
        f"| cache={work_dir}"
    )

    try:
        from tqdm import tqdm
    except ImportError:
        tqdm = None  # type: ignore[assignment]

    print("  [1/5] Scanning PDF layout...", flush=True)
    profile = extract_book_layout(pdf_path)
    total_target = len(page_indices) if page_indices is not None else profile.page_count
    print(
        f"        pages={profile.page_count} toc={list(profile.toc_pages)} "
        f"chapters={len(profile.chapter_openings)} footnotes={len(profile.footnote_zones)}",
        flush=True,
    )

    if tqdm is not None:
        with tqdm(total=total_target, desc="  [2/5] Geometry", unit="page", dynamic_ncols=True) as pbar:
            geoms = extract_page_geoms(
                pdf_path, page_indices=page_indices, profile=profile, on_progress=pbar.update
            )
    else:
        print(f"  [2/5] Extracting geometry ({total_target} pages)...", flush=True)
        geoms = extract_page_geoms(pdf_path, page_indices=page_indices, profile=profile)
    target_pages = sorted(geoms.keys())

    ocr_texts: dict[int, str] | None = None
    if cls.mode == "needs_ocr":
        # Skip blank/cover pages with zero text & no lines if page 0 is cover
        ocr_targets = [p for p in target_pages if not (p == 0 and not geoms[p].lines)]
        cache_dir = work_dir / "ocr_pages"

        if tqdm is not None:
            with tqdm(total=len(ocr_targets), desc="  [3/5] OCR", unit="page", dynamic_ncols=True) as pbar:
                def _prog(done: int, total: int, pidx: int, cached: bool) -> None:
                    delta = done - pbar.n
                    if delta > 0:
                        pbar.update(delta)
                    pbar.set_postfix_str("cached" if cached else f"p{pidx}", refresh=False)

                ocr_texts = ocr_pages(
                    pdf_path,
                    ocr_targets,
                    cache_dir,
                    backend=args.ocr_backend,
                    batch_size=args.ocr_batch_size,
                    workers=args.ocr_workers,
                    on_progress=_prog,
                )
        else:
            def _prog_plain(done: int, total: int, pidx: int, cached: bool) -> None:
                tag = "cached" if cached else f"p{pidx}"
                print(f"\r  [3/5] OCR {done}/{total} ({tag})", end="", flush=True)

            ocr_texts = ocr_pages(
                pdf_path,
                ocr_targets,
                cache_dir,
                backend=args.ocr_backend,
                batch_size=args.ocr_batch_size,
                workers=args.ocr_workers,
                on_progress=_prog_plain,
            )
            print()
    else:
        print("  [3/5] OCR skipped (clean_digital)", flush=True)

    if tqdm is not None:
        with tqdm(total=len(target_pages), desc="  [4/5] BookIR", unit="page", dynamic_ncols=True) as pbar:
            ir = assemble_book_ir(
                pdf_path,
                work_dir,
                page_indices=target_pages,
                ocr_texts=ocr_texts,
                profile=profile,
                geoms=geoms,
                title=args.title,
                author=args.author,
                language=args.lang,
                cover_page=args.cover_page,
                no_cover=args.no_cover,
                on_progress=pbar.update,
            )
    else:
        print(f"  [4/5] Assembling BookIR ({len(target_pages)} pages)...", flush=True)
        ir = assemble_book_ir(
            pdf_path,
            work_dir,
            page_indices=target_pages,
            ocr_texts=ocr_texts,
            profile=profile,
            geoms=geoms,
            title=args.title,
            author=args.author,
            language=args.lang,
            cover_page=args.cover_page,
            no_cover=args.no_cover,
        )
    ir_path = save_ir(ir, work_dir / "book.ir.json")
    print("        Verifying BookIR...", flush=True)
    check_loops = cls.mode == "needs_ocr"
    try:
        rep = verify_book_ir(ir, strict=not args.lenient, check_ocr_loops=check_loops)
    except Exception as exc:
        print(
            f"  IR cached at {ir_path}. To build EPUB immediately without re-running OCR:\n"
            f"  python main.py --from-ir {ir_path} {epub_path} --lenient",
            file=sys.stderr,
        )
        raise exc
    print(
        f"        IR saved -> {ir_path} | sections={rep.total_sections} words={rep.total_words} "
        f"footnotes={rep.total_footnotes} corrupt={rep.corrupt_word_rate:.4f}",
        flush=True,
    )
    for w in rep.warnings:
        print(f"  WARN: {w}", file=sys.stderr)

    if args.export_md:
        md_path = work_dir / f"{pdf_path.stem}.md"
        md_path.write_text(export_markdown(ir), encoding="utf-8")
        print(f"        Markdown exported -> {md_path}", flush=True)

    if args.skip_epub:
        return ir_path

    built = build_epub_from_ir(
        ir,
        work_dir,
        epub_path,
        profile_name=args.profile,
        unicode_sup=args.unicode_sup,
        verse_layout=args.verse_layout,
        strict_ir=not args.lenient,
        check_ocr_loops=check_loops,
        on_stage=lambda s: print(f"  [5/5] EPUB: {s}...", flush=True),
    )
    print(f"  EPUB verified -> {built}", flush=True)
    return built


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert PDF books to verified EPUB 3 + EPUB 2 via Page-IR"
    )
    parser.add_argument("input_path", nargs="?", type=str, help="PDF file or directory (default: ./input)")
    parser.add_argument("output_path", nargs="?", type=str, help="Output .epub path or directory")
    parser.add_argument("--profile", choices=("xteink-x4", "standard"), default="xteink-x4")
    parser.add_argument("--verse-layout", choices=("grouped", "lines"), default=None, help="Verse layout: 'grouped' (flowing verse-group paragraphs, default for xteink-x4) or 'lines' (one line per verse)")
    parser.add_argument("--unicode-sup", action="store_true", help="Use Unicode superscripts (Stock OS fallback)")
    parser.add_argument("--ocr-backend", choices=("auto", "mlx", "transformers", "llamacpp"), default="auto")
    parser.add_argument("--ocr-workers", type=int, default=0, help="Parallel OCR workers / llama-server -np slots (0=auto: 2-3 on Apple Silicon MLX, 4 on Metal llama.cpp, 1 on Linux CPU)")
    parser.add_argument("--ocr-batch-size", type=int, default=1, help="Pages per MLX batch (default: 1; batch_generate is experimental for Qwen3.5)")
    parser.add_argument("--cache-dir", type=str, default=None, help="Explicit cache/work directory for ocr_pages and book.ir.json")
    parser.add_argument("--force-ocr", action="store_true", help="Force local MoganOCR-TR even on clean digital PDFs")
    parser.add_argument("--no-ocr", action="store_true", help="Disable OCR and extract PDF text layer directly")
    parser.add_argument("--from-ir", type=str, default=None, help="Compile EPUB directly from existing book.ir.json")
    parser.add_argument("--export-md", action="store_true", help="Also write clean Markdown export from BookIR")
    parser.add_argument("--pages", type=str, default=None, help="Optional page subset, e.g. '5,16,87' or '0-20'")
    parser.add_argument("--title", type=str, default=None, help="Override book title metadata")
    parser.add_argument("--author", type=str, default=None, help="Override author metadata")
    parser.add_argument("--lang", type=str, default="tr", help="BCP-47 language code (default: tr)")
    parser.add_argument("--cover-page", type=int, default=None, help="0-based PDF page index to extract as book cover (default: auto-detect page 0)")
    parser.add_argument("--no-cover", action="store_true", help="Disable automatic book cover extraction")
    parser.add_argument("--skip-epub", action="store_true", help="Stop after building & verifying BookIR JSON")
    parser.add_argument("--lenient", action="store_true", help="Warn instead of aborting on IR quality thresholds")
    args = parser.parse_args()

    if args.from_ir:
        ir_path = Path(args.from_ir)
        ir = load_ir(ir_path)
        work_dir = ir_path.parent
        out_arg = args.output_path or args.input_path
        out_path = Path(out_arg) if out_arg else work_dir / f"{ir.metadata.title}.epub"
        if args.export_md:
            (work_dir / f"{ir.metadata.title}.md").write_text(export_markdown(ir), encoding="utf-8")
        built = build_epub_from_ir(
            ir,
            work_dir,
            out_path,
            profile_name=args.profile,
            unicode_sup=args.unicode_sup,
            verse_layout=args.verse_layout,
            strict_ir=not args.lenient,
        )
        print(f"EPUB verified -> {built}")
        return

    input_path = Path(args.input_path) if args.input_path else Path("input")
    queue = _collect_pdfs(input_path)
    if not queue:
        print(f"No PDF files found in {input_path}", file=sys.stderr)
        sys.exit(1)

    failed: list[str] = []
    for pdf_path in queue:
        try:
            _process_pdf(pdf_path, args)
        except Exception as exc:
            print(f"Error processing {pdf_path.name}: {exc}", file=sys.stderr)
            failed.append(pdf_path.name)

    if failed:
        print(f"\nFailed {len(failed)}/{len(queue)} file(s): {', '.join(failed)}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
