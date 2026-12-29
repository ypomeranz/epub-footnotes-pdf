# EPUB to PDF, with real footnotes

Converts an EPUB to a PDF and puts its linked footnotes and endnotes at the bottom of the page that cites them.

## Install

You need two things:

1. **Python 3.10 or newer.**
2. **LaTeX**, which lays out the pages:
   - Windows: [MiKTeX](https://miktex.org/download)
   - Mac: [MacTeX](https://tug.org/mactex/) or [MiKTeX](https://miktex.org/download)
   - Linux (Debian or Ubuntu): `sudo apt install texlive-luatex texlive-latex-recommended texlive-plain-generic texlive-lang-european`

With MiKTeX, open MiKTeX Console once to finish its setup. The first conversion downloads the LaTeX packages it needs, so it can take several minutes.

Then install the app:

```
pip install git+https://github.com/ypomeranz/epub-footnotes-pdf
```

## Use the app

Run this, and a page opens in your browser:

```
epub2pdf
```

Drop in an EPUB, choose your options, and press Convert. Your book never leaves your computer.

## Use the command line

```
epub2pdf book.epub
epub2pdf book.epub -o out.pdf --page a5 --size 12 --margins wide --font "Georgia"
```

| Option | Values | Default |
| --- | --- | --- |
| `--page` | `book` (6 × 9 in), `a5`, `a4`, `letter` | `book` |
| `--font` | any installed font | Libertinus Serif (included) |
| `--size` | text size in points | `11` |
| `--margins` | `narrow`, `normal`, `wide` | `normal` |
| `--spacing` | `tight`, `normal`, `loose` | `normal` |
| `--numbering` | `original`, `chapter`, `page`, `book` | `original` |
| `--ragged` | don't justify the text | |
| `--no-contents` | don't add a contents page | |

`--numbering original` keeps the book's own note numbers. The others restart at 1 every chapter or every page, or count through the whole book.

## What to expect

- **Finding notes.** Notes that the EPUB labels as notes are always found. Many EPUBs don't label them, so the app also recognizes a superscript, bracketed or linked-back number that leads to something that looks like a note. If it misses a note, the link stays in the text and the note stays where it was.
- **Long notes** start on the page that cites them and continue at the bottom of the next one, so that the text above them can fill the page. If a note runs over several pages, another note cited beside it can only start once the long one ends.
- **Placement is checked.** After every conversion the app compares the page of each note with the page of its number, and tells you if any don't match.
- **A note cited twice** is printed on both pages.
- **Layout.** The PDF is typeset afresh. It keeps headings, italics, lists, tables, images and links, but not the book's own fonts, colors or exact spacing. MathML formulas appear as plain text.
- **Languages.** Right-to-left books work. The included font covers Latin, Greek, Cyrillic and Hebrew; for other scripts the app looks for a suitable font on your computer.
- **Copy-protected (DRM) books** can't be converted.

A typical book takes 10 to 60 seconds.

## For developers

```
pip install -e ".[test]"
pytest
```

`book.py` reads the EPUB, `notes.py` finds the notes, `writer.py` turns the HTML into LaTeX for `template.tex`, `convert.py` runs LaTeX and checks the result, and `app.py` serves the page.

The included Libertinus fonts are under the [SIL Open Font License](epub_footnotes/fonts/OFL.txt).
