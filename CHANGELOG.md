# Changelog

## 1.1.1 - 2026-12-27

- Fix local homework to-do and timetable history being overwritten during Home Assistant startup or config-entry reload (#19).
- Restore stored history before publishing entity state, preserve completed homework and existing frozen lessons, and prevent premature history writes.
- Thanks to @mtisat1 for the detailed report, analysis and tested fix proposal.

## 1.1.0 - 2026-12-26

- Promote beta 6 to stable with improved student assignment, percentage grading, optional grade tendencies and a grade fingerprint for automations.
- Reduce API traffic, respect rate limits and improve homework and exam detection.
- Upgrade note: local homework and exam calendar history starts with beta 6 or the stable update. Previously displayed past events may disappear once. Existing to-do items are retained.

## 1.1.0-beta.6 - 2026-12-26

- Fetch journal lessons from today through day 90 and keep up to 365 days of local homework and exam calendar history. Previously imported tasks remain available.
- Track homework by note ID and preserve completion when matching existing tasks.
- Use specific note types for exams and match whole words in descriptions only for generic or missing types.

## 1.1.0-beta.5 - 2026-12-23

- Read calculation rules from the finalgrade list; remove individual detail requests and detail retry logic.
- Fetch the lesson journal once with legacy routes as fallbacks, preserve day-student requests, cache school metadata and groups daily, batch historical years with weekly expiry and support paginated grade and lesson lists.

## 1.1.0-beta.4 - 2026-12-23

- Cache final-grade calculation details for at least 24 hours with staggered expiry and retain successful responses on transient errors.
- Retry rate-limited missing details after the shared cooldown instead of waiting for the next regular poll; log API throttling at debug level.

## 1.1.0-beta.3 - 2026-12-23

- Ignore non-numeric assessments such as `-` and `bestanden` in traditional grade averages while keeping ambiguous numeric values blocked.
- Wait for relevant final-grade rule responses before calculating local averages; retain the weighted fallback only when the rule requests completed without a usable API rule.

## 1.1.0-beta.2 - 2026-12-23

- Configure percentage grading per school year, expose a separate percentage average sensor and retain historic school grades.
- Respect HTTP 429 Retry-After with a shared cooldown, retain setup caches, avoid repeated current-year requests and reduce student checks while withholding ambiguous grades if verification is rate-limited.

## 1.1.0-beta.1 - 2026-12-23

### Added

- Optional setting „Notentendenz anzeigen (+/-)“ (`show_grade_tendency`, off by default). When enabled, grade sensors expose `classwork_grades_text` and `other_grades_text` with grades as shown in beste.schule, e.g. `2+` or `3-`.

- Per-student grade fingerprint sensor for automations that react to individual grade changes, independently of averages.

### Fixed

- Reject percentages and other non-grade values rather than extracting a random digit. Expose unsupported raw values and explicitly marked percentages without inventing a conversion to school grades.

- Preserve initially configured student IDs and refuse refreshes against a different account context; allow removal of obsolete devices.

### Compatibility

- Traditional grade averages and the existing `classwork_grades` / `other_grades` attributes are unchanged. As in beste.schule, a 2+ or 2- still counts as 2.

## 1.0.5-beta.1 - 2026-09-27

### Added

- Add week navigation support for recent `stundenplan-card` releases.
- Add a timetable week-offset number entity for the current and following two weeks.
- Expose `rows_table`, date metadata and `week_offset_entity` on the timetable-card sensor.

### Compatibility

- Keep existing `plan` / `Stunde` dashboard configurations unchanged.
- Keep the existing automatic switch to the upcoming week on weekends for the legacy `plan` attribute.

## 1.0.3 - 2026-08-21

### Fixed

- Limit the HACS catalog entry to Germany with `"country": "DE"`.
- Require Home Assistant 2026.3.0 so the bundled integration brand assets are supported.

## 1.0.2 - 2026-08-17

### Fixed

- Restore timetable-card lesson-number mapping from the new `lessons.times` relation.
- Keep fallback timetable rows grouped by identical start/end times when no lesson number can be resolved.

## 1.0.1 - 2026-08-17

### Fixed

- Restore timetable calendar events after beste.schule moved lesson times behind the `lessons.times` include relation.
- Keep compatibility with the new per-lesson `time` object containing `from` and `to`.

## 1.0.0 - 2026-08-09

First stable release.

### Added

- Reauthentication flow for expired or rejected Personal Access Tokens
- Stable per-student entity, device and local-storage identifiers
- Automatic creation of grade sensors for subjects discovered after setup
- Automated Python tests and code-quality checks

### Improved

- Independent API endpoints load concurrently with a global request limit
- Shared API responses and grade history use bounded, defensive caches
- Timetable generation and timetable-card rows are reused between entities
- One shared timer updates school-time and lesson entities at exact boundaries
- Timetable history is persisted only after changes and survives ID migration
- Homework history is retained for one year instead of growing indefinitely
- Authentication errors reliably trigger Home Assistant reauthentication

### Removed

- Development-only diagnostics from production builds
