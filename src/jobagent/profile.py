"""Load the candidate profile and resume, and write DOCX files."""

from pathlib import Path

import yaml
from docx import Document

from jobagent.settings import Settings


def load_profile(settings: Settings) -> dict:
    path = Path(settings.profile_file)
    if not path.exists():
        raise SystemExit(f"{path} not found. Copy profile.example.yaml to {path} and fill it in.")
    return yaml.safe_load(path.read_text())


def read_resume(path: str) -> str:
    file = Path(path)
    if file.suffix.lower() == ".docx":
        doc = Document(str(file))
        lines = [p.text for p in doc.paragraphs]
        for table in doc.tables:  # many resumes keep content in tables
            lines += [cell.text for row in table.rows for cell in row.cells]
        return "\n".join(line for line in lines if line.strip())
    return file.read_text()


def write_docx(text: str, path: Path) -> None:
    """Render simple markdown (#, ##, - bullets, paragraphs) as a DOCX."""
    doc = Document()
    for raw in text.splitlines():
        line = raw.strip().replace("**", "")
        if not line:
            continue
        if line.startswith("## "):
            doc.add_heading(line[3:], level=2)
        elif line.startswith("# "):
            doc.add_heading(line[2:], level=1)
        elif line.startswith(("- ", "* ")):
            doc.add_paragraph(line[2:], style="List Bullet")
        else:
            doc.add_paragraph(line)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
