import pytest

from jobagent.textutil import mentions, normalize


def test_normalize_unifies_case_punctuation_ampersand_and_thousands():
    assert normalize("  R&D,  CI / CD\n(C++, C#) ") == "r and d ci cd c++ c#"
    assert normalize("1,000,000 users; 1, 2 and 3") == "1000000 users 1 2 and 3"


@pytest.mark.parametrize(
    "text,term",
    [
        ("Worked at Analytical\nEngines Ltd", "analytical engines ltd"),
        ("Worked at Analytical Engines Ltd", "Analytical Engines, Ltd."),
        ("Own the CI/CD pipeline", "CI / CD"),
        ("Research and Development", "Research & Development"),
        ("Served 1000 users", "1,000"),
        ("Python, C++.", "c++"),
        ("Skills: C, Go", "C"),
    ],
)
def test_mentions_ignores_punctuation_and_spacing(text, term):
    assert mentions(text, term)


@pytest.mark.parametrize(
    "text,term",
    [
        ("anything", ""),
        ("anything", " ,. "),
        ("C++ and C#", "C"),
        ("Javascript", "Java"),
        ("C", "C++"),
    ],
)
def test_mentions_keeps_whole_words(text, term):
    assert not mentions(text, term)
