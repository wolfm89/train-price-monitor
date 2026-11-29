"""Facts about the source data that the transform and the gate must agree on."""

# The DB timetable changed at local midnight on this date. Departures before it are 2025-12.
# Not configuration: moving it changes the meaning of the data, and TIMETABLE_REVIEW_AFTER
# fails the build once departures reach the end of the reviewed window.
TIMETABLE_BOUNDARY = "2026-12-13"
TIMETABLE_PREVIOUS = "2025-12"
TIMETABLE_CURRENT = "2026-12"

# The last departure date the current boundary covers. DB changes timetable in mid-December and
# mid-June; when data reaches this date, review the boundary above and move both dates.
TIMETABLE_REVIEW_AFTER = "2027-06-13"

# Observation-era cutoffs. `dense` is the pre-fix era that scraped whole days every minute;
# not configuration for the same reason: these describe what happened, not what we prefer.
# `sparse` runs until the poller fix deployed; `post-fix` starts with the first batch it wrote.
DENSE_ERA_CUTOFF = "2026-09-01 00:00:00"
OBSERVATION_ERA_CUTOFF = "2026-11-13 18:15:49"

# Post-fix observations whose planned duration is impossible are quarantined instead of failing
# the weekly build. The bronze rows are immutable and already written, so a scraper-only guard
# cannot unblock a build that reads them. 3,000 minutes is a 50-hour sanity bound; the 100-row cap
# is 50x the two known rows and keeps a systematic regression from silently dropping a meaningful
# share of the corpus.
MAX_DURATION_MINUTES = 3000
MAX_QUARANTINE_ROWS = 100
QUARANTINE_PREDICATE = (
    f"observed_at >= TIMESTAMP '{OBSERVATION_ERA_CUTOFF}' "
    f"AND (duration_minutes <= 0 OR duration_minutes > {MAX_DURATION_MINUTES} "
    "OR arrival_planned <= departure_planned)"
)

# The compactor's de-duplication key (scraper/src/rows.ts, parquetRowKey). Silver collapses rows
# that share it, and the gate checks the same columns, so both live here.
DEDUPE_KEY: tuple[str, ...] = (
    "observed_at",
    "route_id",
    "service_class",
    "departure_planned",
    "arrival_planned",
    "train_numbers",
    "fare_lowest_eur",
    "journey_id",
)

# A build may drop duplicates, but never a meaningful share of the corpus. The historical corpus
# has 1,164 duplicates in 107M rows (0.001 %); 0.01 % is 10x that baseline.
MAX_DUPLICATE_SHARE = 0.0001
MAX_DUPLICATE_ABSOLUTE = 1000
