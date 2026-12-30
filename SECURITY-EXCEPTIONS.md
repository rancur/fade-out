# Security exceptions

Advisories the dependency audit is told to ignore. Each one is scoped to a single
advisory ID in `backend/pip-audit-ignore.txt`; nothing else in the package is
ignored and the audit itself stays on. `scripts/pip_audit_with_exceptions.py`
fails the audit once PyPI has a release newer than the last affected version,
so every entry here has to be removed when its fix ships.

## CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9): Pillow 13.0.0

- **Advisory:** ImageMath's integer divide and modulo of `INT32_MIN` by `-1`
  overflow and raise SIGFPE. Last affected version 13.0.0; the fix is merged
  upstream but not yet released.
- **Why it does not affect Fade Out:** Fade Out never calls `ImageMath`. It
  uses only `Image`, `ImageDraw`, `ImageFilter`, `ImageFont` and `ImageEnhance`,
  and no installed dependency references `ImageMath` either (checked
  2026-12-30).
- **Added:** 2026-12-30, owner-approved 2026-12-30, so v2.6.7 could ship.
- **Remove:** when Pillow ships the fix. Delete the line from
  `backend/pip-audit-ignore.txt` and this entry, then rebuild and redeploy.
  Tracked in #74.
