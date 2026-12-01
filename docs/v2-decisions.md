# V2 decisions and verification

V2 adds scheduling to the fictional Big Smile Clinic assistant. The default calendar is
in memory. Local developers can opt in to booking on dedicated secondary Google calendars.
Both modes use the same Streamlit chat and `POST /chat` contract.

## Keep workflow decisions in Python

Claude interprets the patient's message and proposes structured updates. The backend owns
accepted preferences, checked offers, exact summaries, and authorization. It renders the
actual booking outcome and saves that reply in history. Explicit state made it possible to test
each transition and failure before introducing workflow or persistence infrastructure.

## Share calendar rules across providers

The scheduler combines calendar busy intervals with the clinic's configured timezone, hours,
service duration, and dentist eligibility. It checks an exact start as requested. Larger
windows use the configured search grid. A Google read failure produces an explicit error.
One shared calendar instance lets a verified booking immediately affect subsequent availability.

## Bind each write to a saved summary

Booking and cancellation each have their own summary ID. The backend accepts approval on a
later turn and serializes calendar changes per dentist in the running process. It saves the
operation before calling the provider and checks the exact event before reporting success.
An uncertain outcome is checked using the original reference. Google cancellation uses a
conditional delete so an event changed after preflight cannot be removed by the stale request.

## Separate local authorization from operation history

Google mode requires an authorized localhost session and an explicit map of owned secondary
calendars. The app uses fictional event records without guests or reminders. Optional refresh
credentials live in an owner-only file outside the repository. The calendar can supply active
app-created bookings after a restart. Conversation history, pending approvals, and operation
reconciliation state live in memory. The locks coordinate one API process.

## Verification

- Offline tests exercise extraction validation, preference updates, availability, consent,
  booking and cancellation failure paths, repeats, call ordering, and Streamlit/FastAPI
  integration with stubbed providers.
- Live Streamlit runs covered blocked and free slots, verified booking, and cancellation.
  Google independently reported the cancelled test event. A separate read recovered an
  earlier verified event after an API restart. [Implementation record](v2-scope.md#google-calendar-phase)
- The release evaluation used live Claude with fictional English and Portuguese conversations
  and fresh mock calendars. All nine transcripts met their functional criteria after fixing
  how the backend handles refusal. [Results and review](v2-evaluation.md)
- The frozen lockfile installed in a clean checkout. All 761 offline tests passed, along with
  Ruff lint and formatting, the API and Streamlit smoke checks, and the offline chat demo.

## V3 handoff

Use the existing Python transitions and tests as the baseline for LangGraph. Add durable
conversation and calendar-operation state after the graph migration. Patient identity,
authenticated changes, and rescheduling need their own policy and tests.
