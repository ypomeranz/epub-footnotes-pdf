"""Convert an EPUB file to a PDF file."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

import typst  # only used to turn the book's images into PDFs that LaTeX can place

from .book import Book, EpubError
from .notes import extract_notes
from .writer import LANGUAGES, Writer, escape, symbols_only

PAGE_SIZES = {
    "book": ("Book (6 × 9 in)", "6in", "9in"),
    "a5": ("A5", "148mm", "210mm"),
    "a4": ("A4", "210mm", "297mm"),
    "letter": ("US Letter", "8.5in", "11in"),
}
MARGINS = {"narrow": ("Narrow", 0.08), "normal": ("Normal", 0.12), "wide": ("Wide", 0.17)}
SPACING = {"tight": ("Tight", 1.15), "normal": ("Normal", 1.28), "loose": ("Loose", 1.5)}
NUMBERING = {
    "original": "Same as in the book",
    "chapter": "Restart every chapter",
    "page": "Restart every page",
    "book": "1, 2, 3… through the whole book",
}
DEFAULT_FONT = "Libertinus Serif"
HERE = Path(__file__).parent
NO_LATEX = (
    "LaTeX was not found on this computer. Install it once, then try again:\n"
    "  Windows: MiKTeX, from https://miktex.org/download\n"
    "  Mac: MacTeX, from https://tug.org/mactex/\n"
    "  Linux: the packages texlive-luatex, texlive-latex-recommended and texlive-plain-generic")


@dataclass
class Options:
    page: str = "book"
    font: str = DEFAULT_FONT
    size: float = 11
    margins: str = "normal"
    spacing: str = "normal"
    numbering: str = "original"
    justify: bool = True
    contents: bool = True

    def __post_init__(self):
        for name, allowed in (("page", PAGE_SIZES), ("margins", MARGINS),
                              ("spacing", SPACING), ("numbering", NUMBERING)):
            if getattr(self, name) not in allowed:
                raise ValueError(f"{name} must be one of: {', '.join(allowed)}")
        if not 6 <= self.size <= 30:
            raise ValueError("The text size must be between 6 and 30.")


@dataclass
class Result:
    title: str
    pages: int
    notes: int
    misplaced: int  # notes that do not start on the page that cites them
    warnings: list


class Images:
    """Saves the book's images as PDF files, which is a format LaTeX accepts."""

    def __init__(self, book, folder):
        self.book, self.folder = book, folder
        self.known, self.saved, self.failed = {}, 0, 0

    def add(self, path):
        if path not in self.known:
            data = self.book.read(path) if path else None
            self.known[path] = self.add_data(data) if data else None
        return self.known[path]

    def add_data(self, data):
        kind = "svg" if b"<svg" in data[:4000] else "img"
        original = self.folder / f"original.{kind}"
        original.write_bytes(data)
        page = ("#set page(width: auto, height: auto, margin: 0pt, fill: none)\n"
                f'#image("{original.name}")')
        try:
            pdf = typst.compile(page.encode(), root=str(self.folder), pdf_tags=False)
        except Exception:  # damaged, or in a format nobody supports
            self.failed += 1
            return None
        self.saved += 1
        name = f"image{self.saved}.pdf"
        (self.folder / name).write_bytes(pdf)
        return name


def find_lualatex():
    """Look on PATH, and where Mac and Windows installers put it."""
    # MiKTeX for Mac uses ~/bin, which is usually not on PATH.
    places = ["/Library/TeX/texbin", os.path.expanduser("~/bin"), "/opt/homebrew/bin", "/usr/local/bin"]
    for variable, rest in (("LOCALAPPDATA", r"Programs\MiKTeX\miktex\bin\x64"),
                           ("PROGRAMFILES", r"MiKTeX\miktex\bin\x64")):
        if os.environ.get(variable):
            places.append(os.path.join(os.environ[variable], rest))
    return shutil.which("lualatex") or shutil.which("lualatex", path=os.pathsep.join(places))


# Languages in scripts that the default font doesn't have.
OTHER_SCRIPTS = {"arabic", "persian", "urdu", "japanese", "chinese", "korean", "hindi", "thai"}
# Fonts that come with Windows and macOS and cover many scripts.
COMMON_FONTS = [
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf", "/Library/Fonts/Arial Unicode.ttf",
    *(rf"C:\Windows\Fonts\{name}" for name in (
        "arial.ttf", "seguisym.ttf", "msyh.ttc", "msgothic.ttc", "malgun.ttf", "Nirmala.ttc"))]


def latex_problem():
    """What to tell someone whose LaTeX can't be found, or None if it can."""
    if find_lualatex():
        return None
    if any(os.path.exists(os.path.expanduser(folder + "/Applications/MiKTeX Console.app"))
           for folder in ("", "~")):
        return ("MiKTeX is on this Mac, but its setup is not finished. Open MiKTeX Console from "
                "your Applications folder, choose the private setup, then try again.")
    return NO_LATEX


def fonts_for(characters):
    """Installed font files that together cover `characters`, best first."""
    found = [path for path in COMMON_FONTS if os.path.exists(path)]
    fc_list = shutil.which("fc-list")
    if found or not fc_list:
        return found
    characters = sorted(characters)
    covering = {}  # character -> {font file: is it a regular style}
    for character in characters[:: len(characters) // 40 + 1]:
        done = subprocess.run([fc_list, f":charset={ord(character):x}", "file", "style"],
                              stdin=subprocess.DEVNULL, capture_output=True)
        lines = done.stdout.decode("utf-8", "replace").splitlines()
        covering[character] = {
            path: "Regular" in style for path, _, style in (line.partition(":") for line in lines)
            if path.lower().endswith((".ttf", ".otf", ".ttc"))}
    left = {c for c in covering if covering[c]}
    while left and len(found) < 5:
        votes = {}
        for c in left:
            for path, regular in covering[c].items():
                count, _ = votes.get(path, (0, 0))
                votes[path] = (count + 1, regular)
        best = max(sorted(votes), key=votes.get)
        found.append(best)
        left = {c for c in left if best not in covering[c]}
    return found


def fonts_source(font, extra, language):
    if extra and language in OTHER_SCRIPTS:
        # The book's own script needs its own font, not one glyph here and there.
        return (f"\\babelfont{{rm}}[Path=./,RawFeature={{fallback=bookfallback}}]{{{extra[0]}}}\n"
                + fonts_source(DEFAULT_FONT, (), None).split("\n", 1)[1])
    own = ("Path=./,Extension=.otf,UprightFont=*-Regular,ItalicFont=*-Italic,"
           "BoldFont=*-Bold,BoldItalicFont=*-BoldItalic")
    if extra:
        own += ",RawFeature={fallback=bookfallback}"
    default = f"\\babelfont{{rm}}[{own}]{{LibertinusSerif}}\n"
    mono = ("\\babelfont{tt}[Path=./,Extension=.otf,UprightFont=*-Regular,"
            "RawFeature={fallback=bookfallback}]{LibertinusMono}\n")
    if font == DEFAULT_FONT:
        return default + mono
    name = escape(font)
    return (f"\\IfFontExistsTF{{{name}}}{{\\babelfont{{rm}}[RawFeature={{fallback=bookfallback}}]"
            f"{{{name}}}}}{{\\typeout{{FONT NOT FOUND}}{default}}}\n{mono}")


def part_of(length, share):
    """A share of a length such as "6in", in the same unit."""
    return f"{float(length[:-2]) * share:.4f}{length[-2:]}"


def document(book, options, writer, body, extra_fonts=(), arabic_font=None):
    """Fill in template.tex."""
    _, width, height = PAGE_SIZES[options.page]
    edge = MARGINS[options.margins][1]
    line = SPACING[options.spacing][1]
    main = writer.book_language
    languages = f"\\babelprovide[import,main]{{{main or 'english'}}}\n"
    languages += "".join(f"\\babelprovide[import]{{{name}}}\n" for name in sorted(writer.languages - {main or 'english'}))
    if not main:
        languages += "\\AtBeginDocument{\\hyphenpenalty=10000 }\n"  # no patterns for it
    fonts = fonts_source(options.font, extra_fonts, main)
    if arabic_font and main not in OTHER_SCRIPTS:
        # Arabic letters only join up when they are set as Arabic.
        languages = languages.replace("\\babelprovide[import]{arabic}\n", "")
        languages += "\\babelprovide[import,onchar=ids fonts]{arabic}\n"
        fonts += f"\\babelfont[arabic]{{rm}}[Path=./]{{{arabic_font}}}\n"
    ragged = "\\def\\notealign{}" if options.justify else (
        "\\AtBeginDocument{\\rightskip=0pt plus 3em \\hyphenpenalty=5000 }\n"
        "\\def\\notealign{\\rightskip=0pt plus 3em \\hyphenpenalty=5000 }")
    values = {
        "basesize": "12pt" if options.size > 11.5 else "11pt" if options.size > 10.5 else "10pt",
        "width": width, "height": height,
        # Not in terms of \paperwidth, which is still US Letter's when these are read.
        "side": part_of(width, edge), "top": part_of(height, edge * .8),
        "bottom": part_of(height, edge * .95),
        "languages": languages, "fonts": fonts,
        "fallback": "".join(f'"file:{name}:mode=node;", ' for name in extra_fonts),
        "title": escape(book.title), "author": escape(", ".join(book.authors)),
        "ragged": ragged, "body": body,
    }
    for name, scale, spacing in (("size", 1, line), ("smallsize", .92, line), ("notesize", .82, 1.2),
                                 ("size1", 1.15, 1.2), ("size2", 1.35, 1.2), ("size3", 1.6, 1.2)):
        values[name] = f"{options.size * scale:.2f}"
        values[name.replace("size", "leading")] = f"{options.size * scale * min(line, spacing):.2f}"
    template = (HERE / "template.tex").read_text(encoding="utf-8")
    return re.sub(r"<<(\w+)>>", lambda m: values[m.group(1)], template)


def contents_page(book, writer):
    lines = [f"\\ContentsLine{{{min(level, 6)}}}{{{escape(title)}}}{{toc{number}}}"
             for number, (level, title, _, _) in enumerate(book.toc)
             if number in writer.toc_written]
    if len(lines) < 2:
        return ""
    return "\\clearpage\n\\Heading{1}{center}{\\contentsname}\n" + "\n".join(lines) + "\n\\clearpage\n"


def note_numbers(written, numbering, pages):
    """The number to print for every note."""
    if numbering == "original":
        return [note.original for note in written]
    out, count, previous = [], 0, None
    for i, note in enumerate(written):
        group = {"book": 0, "chapter": note.chapter, "page": pages.get(i, 0)}[numbering]
        count = count + 1 if group == previous else 1
        previous = group
        out.append(str(count))
    return out


def read_positions(folder):
    """The page of every note number, and the page where every note starts."""
    marks, texts = {}, {}
    path = folder / "positions.txt"
    for line in path.read_text().splitlines() if path.exists() else ():
        kind, number, page = line.split()
        (marks if kind == "mark" else texts)[int(number)] = int(page)
    return marks, texts


def misplaced_notes(writer, marks, texts):
    return [i for i in range(len(writer.written)) if i not in marks or texts.get(i) != marks[i]]


@lru_cache
def is_miktex(program):
    done = subprocess.run([program, "--version"], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return b"miktex" in done.stdout.lower()


def crashed_after_finishing(done, log):
    """Was LaTeX killed only while it was quitting, with all its files written?

    MiKTeX's Intel version does this on Macs with Apple chips: macOS stops it
    when it frees its memory. "Transcript written" is the last thing it prints.
    """
    return (done.returncode < 0 and b"Transcript written on" in done.stdout
            and "Fatal error occurred" not in log)


def run_latex(program, folder, draft):
    command = [program, "--interaction=nonstopmode", "--halt-on-error", "--no-shell-escape"]
    if is_miktex(program):
        command.append("--enable-installer")  # download missing packages without asking
    if draft:
        command.append("--draftmode")
    flags = {"creationflags": 0x08000000} if os.name == "nt" else {}  # no console window
    done = subprocess.run([*command, "book.tex"], cwd=folder, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **flags)
    path = folder / "book.log"
    log = (path.read_bytes() if path.exists() else done.stdout).decode("utf-8", "replace")
    if done.returncode and not crashed_after_finishing(done, log):
        problem = re.search(r"^!.*(?:\n.*){0,6}", log, re.M)
        raise EpubError("LaTeX could not make the PDF.\n"
                        + (problem.group(0) if problem else log[-600:]))
    return log


def missing_characters(log):
    return set(re.findall(r"^Missing character: There is no (\S)", log, re.M))


def typeset(program, folder, writer, numbering, need_all_characters):
    """Run LaTeX until page numbers and note numbers stop changing.

    With `need_all_characters`, stop early if the fonts lack some.
    """
    def state():
        return [(folder / name).read_bytes() if (folder / name).exists() else b""
                for name in ("book.aux", "book.out")]

    marks, breaks = {}, set()
    for attempt in range(8):
        numbers = note_numbers(writer.written, numbering, marks)
        (folder / "numbers.tex").write_text("".join(
            f"\\expandafter\\def\\csname note@{i}\\endcsname{{{escape(n)}}}\n"
            for i, n in enumerate(numbers)) + "".join(
            f"\\expandafter\\def\\csname break@{i}\\endcsname{{}}\n" for i in sorted(breaks)),
            encoding="utf-8")
        before = state()
        log = run_latex(program, folder, draft=attempt == 0)
        marks, texts = read_positions(folder)
        if need_all_characters and missing_characters(log):
            break
        settled = numbers == note_numbers(writer.written, numbering, marks)
        if attempt and settled and state() == before:
            # Very rarely a note doesn't fit under its line at all. Moving the
            # line to the next page puts them back together. That shifts the
            # pages after it, so fix only one place in any stretch of 50 pages.
            wrong = [i for i in misplaced_notes(writer, marks, texts) if i not in breaks and i in marks]
            if not wrong or attempt >= 6:
                break
            last = -50
            for i in wrong:
                if marks[i] >= last + 50:
                    breaks.add(i)
                    last = marks[i]
    return log, marks, texts


def convert(source, target, options=None):
    """Convert the EPUB at `source` to a PDF at `target`."""
    options = options or Options()
    program = find_lualatex()
    if not program:
        raise EpubError(latex_problem())
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 5000))
    book = Book(source)
    warnings = []
    notes, originals, links = extract_notes(book)
    if options.numbering == "original" and originals and symbols_only(originals):
        options = replace(options, numbering="page")
        warnings.append("The book marks its notes with symbols only, so they are numbered per page.")
    if not notes:
        warnings.append("No linked footnotes or endnotes were found in this book.")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        folder = Path(folder)
        for font in (HERE / "fonts").glob("*.otf"):
            shutil.copy(font, folder)
        images = Images(book, folder)
        writer = Writer(book, notes, originals, links, options, images)
        chapters = writer.book_source()
        if not chapters:
            raise EpubError("This EPUB has no text to convert.")
        if book.cover and not writer.has_cover_page:
            name = images.add(book.cover)
            if name:
                writer.has_cover_page = True
                chapters.insert(0, f"{{\\aligncenter \\Picture{{{name}}}\\par}}\n\\clearpage\n")
        if options.contents:
            chapters.insert(1 if writer.has_cover_page else 0, contents_page(book, writer))
        body = "\n\n".join(chapters)
        extra_fonts, arabic_font, can_retry = [], None, True
        while True:
            (folder / "book.tex").write_text(
                document(book, options, writer, body, extra_fonts, arabic_font), encoding="utf-8")
            log, marks, texts = typeset(program, folder, writer, options.numbering, can_retry)
            missing = missing_characters(log)
            if not (missing and can_retry):
                break
            can_retry, found = False, fonts_for(missing)
            arabic = {c for c in missing if "\u0600" <= c <= "\u06ff"}
            if arabic and found:
                font = (fonts_for(arabic) or found)[0]
                arabic_font = f"arabic{Path(font).suffix.lower()}"
                shutil.copy(font, folder / arabic_font)
            for number, font in enumerate(found):  # try again with fonts that have them
                extra_fonts.append(f"extra{number}{Path(font).suffix.lower()}")
                shutil.copy(font, folder / extra_fonts[-1])
        misplaced = len(misplaced_notes(writer, marks, texts))
        if misplaced:
            warnings.append(f"{misplaced} notes start on a different page from the text that cites them.")
        if "FONT NOT FOUND" in log:
            warnings.append(f'The font "{options.font}" is not installed, so {DEFAULT_FONT} was used.')
        if missing:
            warnings.append("The font has no " + " ".join(sorted(missing)[:12])
                            + ", so these characters are missing. Try another font.")
        if images.failed:
            warnings.append(f"{images.failed} images could not be read and were left out.")
        pages = re.search(r"\((\d+)\s*pages?", re.sub(r"\n", "", log[-3000:]))
        shutil.move(str(folder / "book.pdf"), str(target))
    return Result(book.title, int(pages.group(1)) if pages else 0,
                  len(writer.written), misplaced, warnings)
