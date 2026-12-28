"""Lead lifecycle statuses stored in `job_leads.status`.

new -> matched -> kit_ready -> notified -> applied | dismissed | later
matched | tailor_failed -> tailoring (dashboard Tailor) -> kit_ready | tailor_failed | matched
new -> skipped (prefilter or low score);  matched -> tailor_failed;  any -> error | expired
The JD stage is tracked separately in `job_leads.jd_status`.
"""

NEW = "new"
MATCHED = "matched"
SKIPPED = "skipped"
TAILORING = "tailoring"
TAILOR_FAILED = "tailor_failed"
KIT_READY = "kit_ready"
NOTIFIED = "notified"
APPLIED = "applied"
DISMISSED = "dismissed"
LATER = "later"
EXPIRED = "expired"
ERROR = "error"
