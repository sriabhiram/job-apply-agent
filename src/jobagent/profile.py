"""Load the candidate profile and resume, and write DOCX files."""

import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from docx import Document
from docx.text.paragraph import Paragraph

from jobagent.settings import Settings


def load_profile(settings: Settings) -> dict:
    path = Path(settings.profile_file)
    if not path.exists():
        raise SystemExit(f"{path} not found. Copy profile.example.yaml to {path} and fill it in.")
    return yaml.safe_load(path.read_text())


def read_resume(path: str) -> str:
    file = Path(path)
    if file.suffix.lower() == ".docx":
        return docx_text(Document(str(file)))
    return file.read_text()


def docx_text(doc) -> str:
    lines = [p.text for p in doc.paragraphs]
    for table in doc.tables:  # many resumes keep content in tables
        lines += [cell.text for row in table.rows for cell in row.cells]
    return "\n".join(line for line in lines if line.strip())


def write_docx(text: str, path: Path) -> None:
    """Render simple markdown (#..###### headings, - bullets, paragraphs) as a DOCX."""
    doc = Document()
    for raw in text.splitlines():
        line = raw.strip().replace("**", "")
        if not line:
            continue
        heading = re.match(r"(#{1,6})\s+(.*)", line)
        if heading:
            doc.add_heading(heading[2], level=len(heading[1]))
        elif line.startswith(("- ", "* ")):
            doc.add_paragraph(line[2:], style="List Bullet")
        else:
            doc.add_paragraph(line)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))


# Sections of the base resume that are copied as they are, never reworded.
_LOCKED_SECTIONS = ("education", "award")


@dataclass
class _Slot:
    """One reword-able paragraph: a fixed bold label, then body text that may be replaced."""

    label: str
    body: str
    style: str
    section: str


def _split_runs(paragraph: Paragraph) -> tuple[list, list]:
    """The leading bold runs (a label such as "Languages: ") and the runs after them."""
    runs = list(paragraph.runs)
    cut = 0
    while cut < len(runs) and runs[cut].bold:
        cut += 1
    return runs[:cut], runs[cut:]


class ResumeTemplate:
    """The base resume .docx, reworded in place so its layout and styling stay exactly as is.

    Only the text of body paragraphs (summary, skills, bullets) can change. Headings, the
    contact block, bold labels, dates in headings, paragraph order and the count of paragraphs
    are never touched, so no section, project or bullet can be dropped.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.slots = self._slots(Document(str(self.path)))

    @staticmethod
    def _slots(doc) -> dict[int, _Slot]:
        slots: dict[int, _Slot] = {}
        section = ""  # the contact block above the first heading is never editable
        for index, paragraph in enumerate(doc.paragraphs):
            if paragraph.style.name.startswith("Heading 1"):
                section = paragraph.text.strip().lower() or "-"
                continue
            if paragraph.style.name.startswith("Heading") or not section:
                continue
            label_runs, body_runs = _split_runs(paragraph)
            body = "".join(run.text for run in body_runs)
            if not body.strip(": \t") or any(word in section for word in _LOCKED_SECTIONS):
                continue
            # A ": " left after the label stays where it is; only the text after it is reworded.
            lead = re.match(r"[:\s]*", body)[0]
            label = "".join(run.text for run in label_runs) + lead
            slots[index] = _Slot(label, body[len(lead) :], paragraph.style.name, section)
        return slots

    def outline(self) -> str:
        """The resume for the model: editable paragraphs carry a [number], the rest do not."""
        lines = []
        for index, paragraph in enumerate(Document(str(self.path)).paragraphs):
            if not paragraph.text.strip():
                continue
            slot = self.slots.get(index)
            if slot is None:
                lines.append(f"      (fixed) {paragraph.text}")
            elif slot.label:
                lines.append(f"[{index}] {slot.label}\u2016 {slot.body}")
            else:
                lines.append(f"[{index}] {slot.body}")
        return "\n".join(lines)

    def render(self, edits: dict[int, str]) -> tuple:
        """The resume with `edits` applied (paragraph number -> new body text).

        Returns the document and the problems found with the edits.
        """
        doc = Document(str(self.path))
        problems = []
        for index, text in edits.items():
            if index not in self.slots:
                problems.append(f"paragraph {index} cannot be edited")
                continue
            text = " ".join(text.replace("**", "").split())
            if not text:
                problems.append(f"paragraph {index} was emptied; keep every paragraph")
                continue
            _, body_runs = _split_runs(doc.paragraphs[index])
            lead = re.match(r"[:\s]*", "".join(run.text for run in body_runs))[0]
            body_runs[0].text = lead + text
            for run in body_runs[1:]:
                run.text = ""
        return doc, problems

    def save(self, edits: dict[int, str], path: Path) -> None:
        doc, _ = self.render(edits)
        path.parent.mkdir(parents=True, exist_ok=True)
        doc.save(str(path))
