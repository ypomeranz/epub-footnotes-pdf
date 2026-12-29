"""Command line: `epub2pdf` opens the app, `epub2pdf book.epub` converts."""
import argparse
import sys
from pathlib import Path

from .book import EpubError
from .convert import DEFAULT_FONT, MARGINS, NUMBERING, PAGE_SIZES, SPACING, Options, convert


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="epub2pdf",
        description="Convert an EPUB to a PDF, with its linked footnotes and endnotes at the "
                    "bottom of the page. Run it without a file to open the app.")
    parser.add_argument("epub", nargs="?", help="the EPUB file to convert")
    parser.add_argument("-o", "--output", help="the PDF to write (default: next to the EPUB)")
    parser.add_argument("--page", choices=PAGE_SIZES, default="book", help="page size")
    parser.add_argument("--font", default=DEFAULT_FONT, help="any installed font")
    parser.add_argument("--size", type=float, default=11, help="text size in points")
    parser.add_argument("--margins", choices=MARGINS, default="normal")
    parser.add_argument("--spacing", choices=SPACING, default="normal", help="line spacing")
    parser.add_argument("--numbering", choices=NUMBERING, default="original",
                        help="how to number the notes")
    parser.add_argument("--ragged", action="store_true", help="don't justify the text")
    parser.add_argument("--no-contents", action="store_true",
                        help="don't add a contents page with page numbers")
    args = parser.parse_args(argv)
    if not args.epub:
        from .app import run
        return run()
    try:
        options = Options(args.page, args.font, args.size, args.margins, args.spacing,
                          args.numbering, not args.ragged, not args.no_contents)
        source = Path(args.epub)
        target = Path(args.output) if args.output else source.with_suffix(".pdf")
        result = convert(source, target, options)
    except (EpubError, ValueError, OSError) as err:
        sys.exit(f"Error: {err}")
    for warning in result.warnings:
        print(f"Note: {warning}")
    print(f"Saved {target}: {result.pages} pages, {result.notes} notes.")
