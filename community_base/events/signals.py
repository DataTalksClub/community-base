from django.dispatch import Signal

event_cancelled = Signal()
event_published = Signal()
event_registered = Signal()
event_rescheduled = Signal()
event_unregistered = Signal()
# Sent once a member registers for a whole series and its seats are committed
# (standing, series, user, summary, registrations newly created).
series_registered = Signal()
# Sent for each seat a session added later gave a standing registrant
# (``series``, ``user``, ``registration``), once the fan-out is committed.
series_occurrence_enrolled = Signal()
# Sent in the reconciliation job transaction once the full set of occurrence
# seats is available (event, series). Listeners can stage a durable bulk send.
series_occurrence_reconciled = Signal()
# Sent when a standing series registration ends (``series``, ``user`` and
# ``cancelled``: the seats it created and lost).
series_registration_cancelled = Signal()
