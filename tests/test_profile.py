from docx import Document

from jobagent.profile import read_resume, write_docx


def test_read_resume_includes_table_cells_and_plain_text(tmp_path):
    from docx import Document

    doc = Document()
    doc.add_paragraph("Ada Lovelace")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "Python, SQL"
    path = tmp_path / "r.docx"
    doc.save(str(path))
    assert read_resume(str(path)) == "Ada Lovelace\nPython, SQL"

    txt = tmp_path / "r.md"
    txt.write_text("# plain")
    assert read_resume(str(txt)) == "# plain"


def test_write_docx_creates_parent_dirs(tmp_path):
    target = tmp_path / "a" / "b" / "x.docx"
    write_docx("# Title\ntext", target)
    assert target.exists()


def test_write_docx_renders_every_heading_level(tmp_path):
    target = tmp_path / "h.docx"
    write_docx("# A\n## B\n### C\n#### D\ntext", target)
    styles = [p.style.name for p in Document(str(target)).paragraphs]
    assert styles == ["Heading 1", "Heading 2", "Heading 3", "Heading 4", "Normal"]
