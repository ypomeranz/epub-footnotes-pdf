"""Each test builds a tiny EPUB, converts it, and reads the PDF back."""
import json
import os
import shutil
import threading
import urllib.error
import urllib.request
import zipfile

import pymupdf
import pytest

from epub_footnotes.app import make_server
from epub_footnotes.book import EpubError
from epub_footnotes.convert import MARGINS, PAGE_SIZES, Options, convert, find_lualatex, run_latex

needs_latex = pytest.mark.skipif(not shutil.which("lualatex"), reason="LaTeX is not installed")
FILLER = "<p>" + "Plain words fill the page so that it runs on. " * 60 + "</p>"
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360f8cfc0f01f0005000201a5f645400000000049454e44ae426082")


def make_epub(path, files, lang="en", toc=(), extra=None):
    """files maps a name to the HTML of its body (or a whole document)."""
    items, refs = "", ""
    with zipfile.ZipFile(path, "w") as out:
        out.writestr("mimetype", "application/epub+zip")
        out.writestr("META-INF/container.xml", '<container xmlns="urn:oasis:names:tc:opendocument:'
                     'xmlns:container"><rootfiles><rootfile full-path="OEBPS/book.opf"/></rootfiles></container>')
        for name, body in files.items():
            items += f'<item id="{name}" href="{name}.xhtml" media-type="application/xhtml+xml"/>'
            refs += f'<itemref idref="{name}"/>'
            out.writestr(f"OEBPS/{name}.xhtml", body if "<html" in body else
                         '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" '
                         f'xmlns:epub="http://www.idpf.org/2007/ops"><body>{body}</body></html>')
        if toc:
            items += '<item id="nav" href="nav.xhtml" properties="nav" media-type="application/xhtml+xml"/>'
            entries = "".join(f'<li><a href="{href}">{title}</a></li>' for title, href in toc)
            out.writestr("OEBPS/nav.xhtml", '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub='
                         f'"http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol>{entries}</ol></nav></body></html>')
        for name, data in (extra or {}).items():
            out.writestr(name, data)
        out.writestr("OEBPS/book.opf", '<package xmlns="http://www.idpf.org/2007/opf" '
                     'xmlns:dc="http://purl.org/dc/elements/1.1/"><metadata><dc:title>Test &amp; 100% #1</dc:title>'
                     f"<dc:language>{lang}</dc:language></metadata><manifest>{items}</manifest>"
                     f"<spine>{refs}</spine></package>")
    return path


@pytest.fixture
def pdf(tmp_path):
    def build(files, options=None, **kwargs):
        make_epub(tmp_path / "book.epub", files, **kwargs)
        result = convert(tmp_path / "book.epub", tmp_path / "book.pdf", options)
        pages = [" ".join(p.get_text().split()) for p in pymupdf.open(tmp_path / "book.pdf")]
        return result, pages
    return build


def assert_together(pages, *pairs):
    """Each (text, note) pair must share a page, with the note once, below the text."""
    for text, note in pairs:
        where = [n for n, page in enumerate(pages) if note in page]
        assert len(where) == 1, (note, where)
        assert text in pages[where[0]], (text, note)
        assert pages[where[0]].index(text) < pages[where[0]].index(note)


# How different publishers mark up notes. Every book has the same two notes.
STYLES = {
    "epub3 labels": {
        "a": f'<p>First cited<a epub:type="noteref" href="#n1">1</a>.</p>{FILLER * 3}'
             '<p>Second cited<a epub:type="noteref" href="#n2">2</a>.</p>'
             '<aside epub:type="footnote" id="n1"><p>Note one.</p></aside>'
             '<aside epub:type="footnote" id="n2"><p>Note two.</p></aside>'},
    "endnotes file": {
        "a": f'<p>First cited<a id="r1" href="z.xhtml#n1" epub:type="noteref">1</a>.</p>{FILLER * 3}'
             '<p>Second cited<a id="r2" href="z.xhtml#n2" epub:type="noteref">2</a>.</p>',
        "z": '<section epub:type="endnotes"><h2>Notes</h2><ol>'
             '<li id="n1"><p>Note one. <a href="a.xhtml#r1" epub:type="backlink">↩</a></p></li>'
             '<li id="n2"><p>Note two. <a href="a.xhtml#r2" epub:type="backlink">↩</a></p></li></ol></section>'},
    "calibre": {
        "a": f'<p>First cited<sup><a id="r1" href="z.xhtml#n1">1</a></sup>.</p>{FILLER * 3}'
             '<p>Second cited<sup><a id="r2" href="z.xhtml#n2">2</a></sup>.</p>',
        "z": '<p class="c1">NOTES</p><p class="c2"><a id="n1" href="a.xhtml#r1">1</a>. Note one.</p>'
             '<p class="c2"><a id="n2" href="a.xhtml#r2">2</a>. Note two.</p>'},
    "gutenberg": {
        "a": f'<p>First cited<a id="r1"></a><a href="#n1" class="fnanchor">[1]</a>.</p>{FILLER * 3}'
             '<p>Second cited<a id="r2"></a><a href="#n2" class="fnanchor">[2]</a>.</p><h3>FOOTNOTES:</h3>'
             '<div class="footnote"><p><a id="n1"></a><a href="#r1"><span class="label">[1]</span></a> Note one.</p></div>'
             '<div class="footnote"><p><a id="n2"></a><a href="#r2"><span class="label">[2]</span></a> Note two.</p></div>'},
    "superscript, no backlink": {
        "a": f'<p>First cited<a href="z.xhtml#n1"><sup>1</sup></a>.</p>{FILLER * 3}'
             '<p>Second cited<a href="z.xhtml#n2"><sup>2</sup></a>.</p>',
        "z": '<h1>Endnotes</h1><p id="n1">1 Note one.</p><p id="n2">2 Note two.</p>'},
    "anchors between paragraphs": {
        "a": f'<p>First cited<sup><a href="z.xhtml#n1">1</a></sup>.</p>{FILLER * 3}'
             '<p>Second cited<sup><a href="z.xhtml#n2">2</a></sup>.</p>',
        "z": '<h1>Notes</h1><a id="n1"></a><p>1. Note one.</p><a id="n2"></a><p>2. Note two.</p>'},
    "one paragraph with line breaks": {
        "a": f'<p>First cited<sup><a id="r1" href="#n1">1</a></sup>.</p>{FILLER * 3}'
             '<p>Second cited<sup><a id="r2" href="#n2">2</a></sup>.</p><hr/>'
             '<p><a id="n1" href="#r1">1</a> Note one.<br/><a id="n2" href="#r2">2</a> Note two.</p>'},
    "table of notes": {
        "a": f'<p>First cited<sup><a id="r1" href="#n1">1</a></sup>.</p>{FILLER * 3}'
             '<p>Second cited<sup><a id="r2" href="#n2">2</a></sup>.</p>'
             '<table><tr><td><a id="n1" href="#r1">1</a></td><td>Note one.</td></tr>'
             '<tr><td><a id="n2" href="#r2">2</a></td><td>Note two.</td></tr></table>'},
    "definition list": {
        "a": f'<p>First cited [<a id="r1" href="#n1">1</a>].</p>{FILLER * 3}'
             '<p>Second cited [<a id="r2" href="#n2">2</a>].</p>'
             '<dl><dt id="n1">[<a href="#r1">1</a>]</dt><dd>Note one.</dd>'
             '<dt id="n2">[<a href="#r2">2</a>]</dt><dd>Note two.</dd></dl>'},
    "a file for every note": {
        "a": f'<p>First cited<sup><a id="r1" href="n1.xhtml">1</a></sup>.</p>{FILLER * 3}'
             '<p>Second cited<sup><a id="r2" href="n2.xhtml">2</a></sup>.</p>',
        "n1": '<p><a href="a.xhtml#r1">1</a> Note one.</p>', "n2": '<p><a href="a.xhtml#r2">2</a> Note two.</p>'},
}


@needs_latex
@pytest.mark.parametrize("style", STYLES)
def test_notes_move_to_their_page(pdf, style):
    result, pages = pdf(STYLES[style])
    assert (result.notes, result.misplaced) == (2, 0)
    assert_together(pages, ("First cited", "Note one."), ("Second cited", "Note two."))
    assert pages[0].count("Note") == 1 and "Note two." in pages[-1]  # nothing left behind
    text = " ".join(pages)
    assert "↩" not in text and "[" not in text and "NOTES" not in text.upper()
    assert "1 Note one." in text and "2 Note two." in text  # no doubled numbers


@needs_latex
def test_ordinary_links_are_left_alone(pdf):
    result, pages = pdf({
        "toc": '<h1>Chapters</h1><p id="t1"><a href="a.xhtml#c1">1</a></p><p id="t2"><a href="a.xhtml#c2">2</a> Two</p>',
        "a": '<h2 id="c1"><a href="toc.xhtml#t1">1</a></h2><p>Opening text, see <a href="#c2">chapter two</a>.</p>'
             '<h2 id="c2"><a href="toc.xhtml#t2">2</a></h2><p id="p9">Closing text.</p>',
        "index": '<p>Apples, <a href="a.xhtml#p9">9</a>, <a href="a.xhtml#c1">12</a></p>'})
    assert result.notes == 0
    assert "Closing text." in pages[-2]


@needs_latex
def test_long_dense_and_nested_notes(pdf):
    """Many notes per page, notes longer than a page, notes in notes, tables and headings."""
    refs = "".join(f'<p>Body{n:03} has some words<a epub:type="noteref" href="z.xhtml#n{n}">{n}</a> and '
                   + "more words " * (n % 7 * 12) + "</p>" for n in range(1, 121))
    notes = "".join(f'<li id="n{n}"><p>Text{n:03} ' + "of the note " * (900 if n == 50 else n % 11 * 9)
                    + "</p><p>Second part.</p></li>" for n in range(1, 121))
    result, pages = pdf({
        "a": refs + '<h2>Heading<a epub:type="noteref" href="z.xhtml#h">121</a></h2>'
             '<p>Outer<a epub:type="noteref" href="z.xhtml#o">122</a></p>'
             '<table><tr><td>Cell<a epub:type="noteref" href="z.xhtml#t">124</a></td><td>b</td></tr></table>',
        "z": f'<ol>{notes}<li id="h">HeadNote</li><li id="o">OuterNote<a epub:type="noteref" href="#i">123</a></li>'
             '<li id="i">InnerNote</li><li id="t">TableNote</li></ol>'})
    assert (result.notes, result.misplaced) == (124, 0)
    assert_together(pages, *((f"Body{n:03}", f"Text{n:03}") for n in range(1, 121)),
                    ("Heading", "HeadNote"), ("Outer", "OuterNote"), ("OuterNote", "InnerNote"), ("Cell", "TableNote"))


@needs_latex
def test_text_fills_pages_above_long_notes(pdf, tmp_path):
    """A note continues on the next page rather than leave a gap above the notes."""
    body = "".join(f'<p>{"Some of the main text. " * (n % 5 * 9 + 8)}<a epub:type="noteref" href="#n{n}">{n}</a></p>'
                   for n in range(1, 61))
    notes = "".join(f'<div epub:type="footnote" id="n{n}">{"Words of a long note. " * (n * 7 % 11 * 10 + 5)}</div>'
                    for n in range(1, 61))
    result, _ = pdf({"a": body + notes})
    assert (result.notes, result.misplaced) == (60, 0)
    gaps = []
    for page in list(pymupdf.open(tmp_path / "book.pdf"))[:-2]:
        rules = [d["rect"].y0 for d in page.get_drawings() if d["rect"].height < 1 and d["rect"].width > 50]
        text = [line["bbox"][3] for block in page.get_text("dict")["blocks"] for line in block["lines"]]
        if rules:
            gaps.append(rules[0] - max(y for y in text if y < rules[0]))
    assert len(gaps) > 10 and max(gaps) < 60  # points; a line of text is 14


@needs_latex
def test_several_paragraphs_in_a_note(pdf):
    result, pages = pdf({
        "a": '<p>Cited<sup><a id="r1" href="#n1">1</a></sup> and<sup><a id="r2" href="#n2">2</a></sup></p>' + FILLER * 3
             + '<p class="fn"><a id="n1" href="#r1">1</a> Start one.</p><p class="more">Rest of one.</p>'
             '<p class="fn"><a id="n2" href="#r2">2</a> Start two.</p><p class="more">Rest of two.</p><p>The end.</p>'})
    assert "Start one. Rest of one. 2 Start two. Rest of two." in pages[0]
    assert "The end." in pages[-1]


@needs_latex
def test_notes_that_mention_other_notes(pdf):
    """"See note 1" inside a note is not a citation, and must not cut the note short."""
    def note(n, text):
        return f'<p class="n" id="e{n}"><a id="note{n}"></a><a href="a.xhtml#r{n}">{n}.</a> {text}</p>'
    result, pages = pdf({
        "a": "".join(f'<p>Cited{n}<sup><a id="r{n}" href="z.xhtml#e{n}">{n}</a></sup></p>{FILLER * 2}' for n in (1, 2, 3)),
        "z": note(1, "Start one.") + note(2, "Start two.")
             + '<p class="n">As mentioned above (<a href="z.xhtml#note1">note 1</a>), middle two.</p><p class="n">End two.</p>'
             + note(3, 'Start three, see <a href="z.xhtml#note2">n. 2</a>.')})
    assert (result.notes, result.misplaced) == (3, 0)
    assert_together(pages, ("Cited1", "Start one."), ("Cited2", "Start two."), ("Cited3", "Start three, see n. 2."))
    assert "2 Start two. As mentioned above (note 1), middle two. End two." in " ".join(pages)
    assert "Cited3" in pages[-2] or "Cited3" in pages[-3]  # nothing left over after the text


@needs_latex
def test_books_that_cite_with_words(pdf):
    result, pages = pdf({"a": '<p>Cited (<a href="#e1">note 1</a>).</p><p id="e1">Note 1. The text.</p>'})
    assert result.notes == 1 and "The text." in pages[0]


@needs_latex
def test_note_continues_in_the_next_file(pdf):
    """Converters split big files anywhere, even in the middle of a note."""
    def note(n, text):
        return f'<p class="n" id="e{n}"><a href="a.xhtml#r{n}">{n}.</a> {text}</p>'
    result, pages = pdf({
        "a": "".join(f'<p>Cited{n}<sup><a id="r{n}" href="z_split_00{n // 3}.xhtml#e{n}">{n}</a></sup></p>'
                     for n in (1, 2, 3, 4)) + FILLER,
        "z_split_000": f'<div>{note(1, "Start one.")}{note(2, "Start two.")}</div>',
        "z_split_001": f'<div><p class="n">Rest of two.</p>{note(3, "Start three.")}{note(4, "Start four.")}</div>'})
    assert result.notes == 4
    assert "1 Start one. 2 Start two. Rest of two. 3 Start three. 4 Start four." in pages[0]


@needs_latex
def test_notes_after_each_paragraph_do_not_swallow_the_text(pdf):
    _, pages = pdf({"a": "".join(
        f'<p>Main{n}<sup><a id="r{n}" href="#n{n}">{n}</a></sup></p><p id="n{n}"><a href="#r{n}">{n}</a> Note{n}</p>'
        f"<p>Middle{n}</p>" for n in (1, 2, 3))})
    assert "Main11 Middle1 Main22 Middle2 Main33 Middle3 1 Note1 2 Note2 3 Note3" in pages[0]


@needs_latex
@pytest.mark.parametrize("numbering, expected", [
    ("original", ["7", "8", "9"]), ("book", ["1", "2", "3"]),
    ("chapter", ["1", "2", "1"]), ("page", ["1", "1", "1"])])
def test_numbering(pdf, numbering, expected):
    def ref(n):
        return f'<a epub:type="noteref" href="#n{n}">{n}</a>'
    _, pages = pdf({"a": f"<p>x{ref(7)}</p>{FILLER * 3}<p>x{ref(8)}</p>"
                         '<div epub:type="footnote" id="n7">Seven</div><div epub:type="footnote" id="n8">Eight</div>',
                    "b": f'<p>x{ref(9)}</p><div epub:type="footnote" id="n9">Nine</div>'},
                   Options(numbering=numbering))
    text = " ".join(pages)
    for number, note in zip(expected, ("Seven", "Eight", "Nine")):
        assert f"{number} {note}" in text


@needs_latex
@pytest.mark.parametrize("page, margins", [("book", "normal"), ("a5", "narrow"), ("a4", "wide"), ("letter", "normal")])
def test_margins_follow_the_page_size(pdf, tmp_path, page, margins):
    pdf({"a": FILLER * 6}, Options(page=page, margins=margins))
    first = pymupdf.open(tmp_path / "book.pdf")[0]
    points = [float(size[:-2]) * {"in": 72, "mm": 72 / 25.4}[size[-2:]] for size in PAGE_SIZES[page][1:]]
    assert (first.rect.width, first.rect.height) == pytest.approx(points, abs=1)
    lines = [line["bbox"] for block in first.get_text("dict")["blocks"] for line in block["lines"]]
    lines = [box for box in lines if box[2] - box[0] > 100]  # not the page number
    share = MARGINS[margins][1]
    assert min(box[0] for box in lines[1:]) == pytest.approx(share * points[0], abs=2)
    assert points[0] - max(box[2] for box in lines) == pytest.approx(share * points[0], abs=3)
    assert min(box[1] for box in lines) == pytest.approx(share * .8 * points[1], abs=8)


@needs_latex
def test_text_is_never_read_as_latex(pdf):
    nasty = r"\input{x} $a_b^c$ 50% #1 & {braces} ~tilde~ [brackets] \end{document} -- ''q'' &lt;tag&gt;"
    _, pages = pdf({"a": f'<h1>{nasty}</h1><p>{nasty}<a epub:type="noteref" href="#n">[*]</a></p>'
                         f"<ul><li>[x] {nasty}</li></ul><pre>  {nasty}\n    two</pre>"
                         f'<div epub:type="footnote" id="n">{nasty}</div>'}, toc=[(nasty, "a.xhtml"), ("b", "a.xhtml#n")])
    text = " ".join(pages)
    assert text.count(r"\input{x} $a_b^c$ 50% #1 & {braces} ~tilde~ [brackets] \end{document} -- ''q'' <tag>") >= 4


@needs_latex
def test_structure_images_and_options(pdf):
    svg = '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"><rect width="40" height="40"/></svg>'
    deep = "<ul><li>deep" * 9 + "</li></ul>" * 9
    result, pages = pdf(
        {"a": '<h1>Part</h1><p><img src="ok.png" alt="fine"/><img src="bad.png" alt="Broken picture"/></p>' + svg
              + deep + '<table><tr><td colspan="2" rowspan="2">a</td><td>b</td></tr><tr><td>c</td></tr></table>'
              '<ol start="4" type="i"><li>four</li></ol><blockquote><p>Quote<br/></p></blockquote><hr/><h6>Small</h6>',
         "b": '<p style="text-align:center">Centered<br/>lines</p><p><i>it <em>em</em></i> <u>under</u> &nbsp;&eacute;</p>'},
        Options("a4", "No Such Font", 14, "wide", "loose", "page", False, True),
        toc=[("Part", "a.xhtml"), ("Second", "b.xhtml")],
        extra={"OEBPS/ok.png": PNG, "OEBPS/bad.png": PNG[:40]})
    assert "Contents" in pages[0] and "Second" in pages[0]
    text = " ".join(pages)
    assert "Broken picture" in text and "iv. four" in text and "é" in text
    assert any("No Such Font" in w for w in result.warnings) and any("image" in w for w in result.warnings)


@needs_latex
def test_hebrew_book(pdf):
    result, pages = pdf({"a": '<p>שלום עולם<a epub:type="noteref" href="#n">1</a></p>'
                              '<div epub:type="footnote" id="n">הערה with English</div>'}, lang="he")
    assert result.notes == 1 and not result.warnings
    assert "English" in pages[0]


def test_bad_files_get_clear_errors(tmp_path):
    (tmp_path / "x.epub").write_bytes(b"not a zip")
    make_epub(tmp_path / "drm.epub", {"a": "<p>x</p>"}, extra={
        "META-INF/encryption.xml": '<encryption xmlns:e="http://www.w3.org/2001/04/xmlenc#">'
        '<e:EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/></encryption>'})
    if shutil.which("lualatex"):
        with pytest.raises(EpubError, match="not a valid EPUB"):
            convert(tmp_path / "x.epub", tmp_path / "x.pdf")
        with pytest.raises(EpubError, match="DRM"):
            convert(tmp_path / "drm.epub", tmp_path / "x.pdf")
    with pytest.raises(ValueError):
        Options(size=200)


@needs_latex
def test_app(tmp_path):
    source = make_epub(tmp_path / "in.epub", STYLES["epub3 labels"])
    (tmp_path / "work").mkdir()
    server, address = make_server(tmp_path / "work")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert b"EPUB to PDF" in urllib.request.urlopen(address).read()
        answer = json.load(urllib.request.urlopen(urllib.request.Request(
            address + "convert?page=a5&size=12", data=source.read_bytes(), method="POST")))
        assert answer["notes"] == 2
        assert urllib.request.urlopen(f"{address}pdf/{answer['id']}/My%20book.pdf").read().startswith(b"%PDF")
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(address.rsplit("/", 2)[0] + "/wrong/")
    finally:
        server.shutdown()


@needs_latex
def test_finds_miktex_on_a_mac(tmp_path, monkeypatch):
    """MiKTeX puts its programs in ~/bin, which isn't on PATH."""
    real = shutil.which("lualatex")
    (tmp_path / "bin").mkdir()
    program = tmp_path / "bin" / "lualatex"
    program.write_text(f"""#!/bin/sh
[ "$1" = --version ] && echo "This is LuaHBTeX, Version 1.18.0 (MiKTeX 24.1)" && exit
echo "$@" >> "{tmp_path}/calls"
PATH="{os.environ['PATH']}" HOME="{os.environ['HOME']}"
export PATH HOME
for arg; do shift; [ "$arg" = --enable-installer ] || set -- "$@" "$arg"; done
exec "{real}" "$@"
""")
    program.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/nowhere")
    assert find_lualatex() == str(program)
    result = convert(make_epub(tmp_path / "a.epub", STYLES["calibre"]), tmp_path / "a.pdf")
    assert result.notes == 2
    assert "--enable-installer" in (tmp_path / "calls").read_text()


@needs_latex
def test_latex_setup_without_luatex_commands(pdf, monkeypatch):
    """Some MiKTeX setups don't define the LuaTeX commands that babel uses."""
    from epub_footnotes import convert as module
    real = module.document
    names = ("matheqdirmode", "breakafterdirmode", "prehyphenchar", "textdirection", "bodydirection",
             "partokencontext")
    monkeypatch.setattr(module, "document", lambda *args: "".join(
        f"\\let\\{name}\\undefined\n" for name in names) + real(*args))
    result, _ = pdf(STYLES["calibre"])
    assert (result.notes, result.misplaced) == (2, 0)


def fake_latex(tmp_path, script):
    program = tmp_path / "lualatex"
    program.write_text(f"#!/bin/sh\n[ \"$1\" = --version ] && exit\n{script}\n")
    program.chmod(0o755)
    return str(program)


@pytest.mark.skipif(os.name == "nt", reason="needs a Unix shell")
def test_latex_killed_while_quitting(tmp_path):
    """MiKTeX on Apple chips is killed after it has written everything."""
    program = fake_latex(tmp_path,
                         "echo finished > book.log; echo 'Transcript written on book.log.'; kill -9 $$")
    assert "finished" in run_latex(program, tmp_path, draft=True)


@pytest.mark.skipif(os.name == "nt", reason="needs a Unix shell")
@pytest.mark.parametrize("script", [
    "echo halfway > book.log; kill -9 $$",
    "echo '! Oops.' > book.log; echo ' ==> Fatal error occurred, no output PDF file produced!' >> book.log; "
    "echo 'Transcript written on book.log.'; kill -9 $$",
    "echo '! Oops.' > book.log; echo 'Transcript written on book.log.'; exit 1"])
def test_real_latex_failures_are_reported(tmp_path, script):
    with pytest.raises(EpubError, match="could not make the PDF"):
        run_latex(fake_latex(tmp_path, script), tmp_path, draft=True)
