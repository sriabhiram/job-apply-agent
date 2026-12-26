from jobagent.profile import read_resume
from jobagent.tailor import Tailored, tailor_lead
from tests.fakes import FakeLLM
from tests.test_evaluate import PROFILE, _lead


def test_tailor_lead_writes_docx_and_trims_jd(tmp_path):
    def handler(prompt, schema):
        return Tailored(
            resume_markdown="# Ada Lovelace\n## Skills\n- Python\n- **SQL**",
            cover_letter="Dear team,\n\nI would love to join.",
        )

    llm = FakeLLM(handler)
    lead = _lead(1, jd_text="x" * 10000)
    lead.id = 1
    tailor_lead(lead, PROFILE, "base resume text", llm, str(tmp_path))

    assert lead.resume_path.endswith("resume.docx")
    text = read_resume(lead.resume_path)
    assert "Ada Lovelace" in text and "Python" in text and "SQL" in text and "**" not in text
    assert "I would love to join." in read_resume(lead.cover_letter_path)
    step, prompt = llm.calls[0]
    assert step == "tailor"
    assert "ONLY facts present in the base resume" in prompt and "base resume text" in prompt
    assert "x" * 3000 in prompt and "x" * 3001 not in prompt
