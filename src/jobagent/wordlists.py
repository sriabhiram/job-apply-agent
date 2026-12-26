"""Words the fact check in `tailor.py` treats as ordinary language, one set per category.

To extend: add the lowercase word to the matching set when faithful text is rejected for it.
A trailing "s" is tolerated, so one of singular or plural is enough. Never add technologies,
employers, degrees, certifications, seniority or job-title words: anything listed here can be
written into a resume without being checked.
"""


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


FUNCTION_WORDS = _words(
    """
    a about across additionally after all also am an and any are as at be because been before
    being between both but by can could currently did do does during each finally for from
    furthermore had has have he her here his how however i if in into is it its may me more
    moreover most my no not of on or other our out over per previously recently she should
    since so some such than that the their then there these they this those through to under
    until up via was we were what when where which while who why will with within without
    would you your
    """
)

SALUTATION_WORDS = _words(
    """
    dear hello hi hiring recruiting team sincerely regards thank thanks best kind warm warmly
    yours faithfully cordially respectfully looking forward
    """
)

# Section labels, skill-category subheadings, header labels and everyday resume vocabulary.
STRUCTURAL_WORDS = _words(
    """
    additional address achievement awards career certifications cloud code competencies
    competency contact control core data database date detail development education email
    experience framework full github highlight history hybrid information infrastructure
    interest interview key language library linkedin location methodologies methodology mobile
    name now objective ongoing open operating overview part phone platform portfolio practices
    present current proficiencies proficiency profile programming project publications
    reference remote report reporting review skill software source summary support system
    technical technologies technology testing till time tool version website work professional
    employment selected production deployment analysis design engineering accessibility
    libraries performance visualisation visualization
    """
)

# Bullet verbs and the adjectives that open summaries.
ACTION_WORDS = _words(
    """
    accelerated analysed analyzed applied architected assisted authored automated built
    championed collaborated conducted contributed coordinated created cut debugged dedicated
    defined delivered deployed designed developed documented driven drove enhanced established
    experienced facilitated focused hands having helped implemented improved increased
    initiated integrated introduced launched led leveraged maintained managed mentored migrated
    modernised modernized motivated optimised optimized oversaw owned partnered passionate
    presented prioritised prioritized proficient proven reduced refactored resolved responsible
    results reviewed scaled seeking shipped skilled spearheaded streamlined strengthened strong
    supported tested trained used using worked wrote
    """
)

MONTHS = _words(
    """
    january jan february feb march mar april apr may june jun july jul august aug september
    sept sep october oct november nov december dec
    """
)

# "-ed" words that claim a credential, so they are checked even at the start of a bullet.
CREDENTIAL_WORDS = _words("accredited awarded certified chartered licensed")

# Ways of saying a date range has not ended.
OPEN_ENDED = ("present", "current", "now", "ongoing", "till date")

# Legal forms that a cover letter may leave off a company name.
LEGAL_SUFFIXES = _words("private pvt limited ltd inc llc llp corp corporation plc gmbh")
