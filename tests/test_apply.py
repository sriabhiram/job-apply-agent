from jobagent.apply import build_task
from tests.test_evaluate import PROFILE, _lead


def test_apply_task_has_guardrails_and_candidate_details_but_not_preferences():
    lead = _lead(7)
    task = build_task(lead, PROFILE)
    assert 'Apply for the job "Senior Python Developer" at "Acme"' in task
    assert "https://www.linkedin.com/jobs/view/7/" in task
    assert "Do NOT apply on LinkedIn" in task
    assert "STOP before the final Submit" in task and "NEVER click it" in task
    assert "ada@example.com" in task
    assert "min_score" not in task and "preferences" not in task
