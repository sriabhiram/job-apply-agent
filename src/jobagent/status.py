"""Lead lifecycle statuses stored in `job_leads.status`.

new -> matched -> kit_ready -> notified -> applied | dismissed | later
new -> skipped (prefilter or low score);  matched -> tailor_failed;  any -> error | expired
The JD stage is tracked separately in `job_leads.jd_status`.
"""

NEW = "new"
MATCHED = "matched"
SKIPPED = "skipped"
TAILOR_FAILED = "tailor_failed"
KIT_READY = "kit_ready"
NOTIFIED = "notified"
APPLIED = "applied"
DISMISSED = "dismissed"
LATER = "later"
EXPIRED = "expired"
ERROR = "error"
