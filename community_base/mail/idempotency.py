"""The idempotency key shape shared by every durable mail request and Relay message."""

import re

# Relay stores each member of a batch as `<batch key>:<member key>` under the
# same 255 column it uses for single sends; the package's own column is 200, so
# the shorter bound governs both.
IDEMPOTENCY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
