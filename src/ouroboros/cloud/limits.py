"""Resource ceilings for the portable cloud runtime."""

from __future__ import annotations

# These limits keep a hostile or accidental host turn from turning the
# workspace-local JSON checkpoint into an unbounded queue or memory sink.
MAX_PLAN_STEPS = 256
MAX_COMMAND_BYTES = 16 * 1024
MAX_SEED_BYTES = 64 * 1024
MAX_EVIDENCE_RECORDS = 1_024
MAX_EVIDENCE_NAME_BYTES = 256
MAX_EVIDENCE_VALUE_BYTES = 128 * 1024
MAX_CHECKPOINTS = 256
MAX_OUTPUT_BYTES = 64 * 1024
MAX_RECEIPTS = 64
MAX_STATE_BYTES = 2 * 1024 * 1024

DEFAULT_STEP_TIMEOUT_SECONDS = 300.0
DEFAULT_LOCK_TIMEOUT_SECONDS = 30.0
LOCK_POLL_INTERVAL_SECONDS = 0.01
