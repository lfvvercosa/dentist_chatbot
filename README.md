# Dental AI Assistant

A conversational assistant for a (fictional) dental clinic, built in four incremental versions in one repository. Each version is tagged (`v1.0` … `v4.0`) and runs on its own.

Planning documents live in [documents/](documents/). Per-version scope and decisions live in [docs/](docs/).

## Current release: V2 (`v2.0`)

A Streamlit chat backed by FastAPI and Claude answers clinic questions from
[config/clinic.yaml](config/clinic.yaml), handles demo booking and cancellation, and directs
patients with urgent symptoms to professional care. The backend uses Claude's escalation
decision to select the configured guidance. The assistant replies in Portuguese or English,
matching the patient.

```
Streamlit  →  FastAPI /chat  →  ConversationService  →  Claude
(display)     (HTTP only)       (history, logging)      (LLM)
```

V2 uses mock calendars by default. Local developers can opt in to dedicated Google test
calendars. See the [V2 scope and acceptance checklist](docs/v2-scope.md),
[V2 decisions](docs/v2-decisions.md), and [live English and Portuguese results](docs/v2-evaluation.md).
The original FAQ and appointment-request chatbot remains available at `v1.0`.
See the [V1 scope](docs/v1-scope.md) and [V1 decisions](docs/v1-decisions.md).

The active app collects service, dentist, date/range, and time preferences, calculates checked
demo options, and stores an exact selection. Python validates IDs, eligibility, hours, duration,
timezone, and future starts. Missing details get one backend question at a time; explicit
“any dentist/time” differs from unanswered. Corrections invalidate selection and approval.
FAQs preserve the draft; configured escalation takes priority and clears pending authorization.
When an exact request has no match, the reply identifies the service, dentist, date, and
time and asks whether to try another time or date.

Selection creates an immutable summary with a proposal UUID in `awaiting_confirmation`.
The patient must confirm those exact details in a later turn. Bare consent, selection plus
consent, stale IDs, corrections, refusal, and escalation cannot create an event. Approval
enters `ready_to_book` internally and immediately runs guarded execution; approval alone is
never reported as booking success.

```text
Streamlit → FastAPI /chat → ConversationService (complete turn lock per conversation)
  Claude → validated preference, selection, confirmation, or explicit new-request proposal
  SchedulingWorkflow → validate saved summary and bind authorization
  BookingTurnService → BookingService (booking lock per dentist)
    register operation → exact revalidation + busy recheck → create once → retrieve + verify
  backend result reply → accepted state/history → HTTP response
```

Startup defaults to one shared in-memory MockCalendarService with initially empty calendars
per dentist. The Google test configuration substitutes one shared Google adapter. In each
mode AvailabilityService and BookingService share the same calendar and scheduling
configuration, and created events enter busy reads. The evaluation runner uses the mock.

- `booked`: read-back matched the active event, operation, dentist, service, exact interval,
  and any known event ID. The backend reply shows stored details and a stable `DEMO-…`
  reference, explicitly labeled as a demonstration. Repeats return the same known result.
- `booking_unknown`: a write may have happened but read-back could not verify it. Later
  booking/status turns only retrieve the original operation under the same reference; they
  cannot submit another write or bypass it with another draft.
- An occupied or expired approved slot produces fresh alternatives requiring selection and
  confirmation again. A definite failure clears old authorization before another attempt.

After verified success, an explicitly separate request can start another appointment. Claude
proposes `booking_request_update.action=new` with the current verified operation UUID. Python
validates that binding and new preferences before archiving the old result in `completed_bookings`.
Unmentioned preferences reset. This turn cannot also select or approve a booking. Ordinary
repeats retain the existing result. Draft abandonment leaves earlier events intact.
Cancellation of the current verified booking uses its own confirmation. V2 defers rescheduling.

`booking_operation` is independent of the editable draft and saved before calendar I/O. Later
failures cannot erase it. Prompts include this operation, verified history, calendar mode, and whether
booking is enabled. A later model/decision failure with a protected operation returns its known
backend status without accepting the failed message into history or writing again. Other model
failures still return HTTP 503. Accepted history always saves the actual final reply.

Omitting the optional `booking` dependency constructs ConversationService in read-only mode,
stopping at `ready_to_book`; foundational tests and isolated demos use this mode. API startup
and the evaluation runner inject BookingService. Raw calendar methods alone enforce no consent
or clinic rules.

These guarantees cover one local process sharing service instances. Same-conversation turns
wait on a `threading.Lock`; different conversations proceed independently. The dentist lock
covers recheck/create/verification so competing guarded requests cannot both occupy the same
interval. This provides neither FIFO ordering, generic message deduplication, nor protection
against independent writers. Restart or `--reload` loses state, locks, operations, and mock
events. Offers are unreserved snapshots; there is no offer-age TTL.

## V3 development on `main`

The [V3 chat graph](docs/v3-scope.md#interaction-scheduling-and-reply) coordinates interaction and
triage, scheduling, and reply delivery. It checkpoints the last accepted reply language for each
conversation.
Optional [PostgreSQL persistence](docs/v3-scope.md#postgresql-restart-recovery) lets a conversation
resume after an API restart and stores booking operations in an `appointments` table.
The Streamlit sidebar can create a [local demo patient profile](docs/v3-scope.md#demo-patient-profiles)
and display its verified appointments.
With a demo profile open, chat can [reschedule an upcoming booking](docs/v3-scope.md#reschedule-a-demo-appointment)
to an exact new date and time with the same dentist and service.
The API terminal shows [local chat diagnostics](docs/v3-scope.md#local-chat-observability) for
graph routing, calendar outcomes, and failures.
Run the [V3 workflow evaluation](docs/v3-scope.md#durable-workflow-evaluation) to check
booking, ownership, rescheduling recovery, and cancellation in English and Portuguese.
The `/chat` contract stays the same, and `/openapi.json` reports `3.0.0.dev0` for this development
build. Run `uv sync` to install the updated dependencies.

Use `git switch --detach v2.0` for the released V2 Python workflow in a checkout containing that
tag. Return to V3 development with `git switch main`.

## Offline complete mock chat demo

```bash
uv run python -m scripts.try_chat_booking
```

Scripted SDK responses pass through the real Claude adapter, FastAPI route, conversation
workflow, and guarded mock. No key, network, or server is needed. Fixed fictional dates cover
verified creation, repeats, a separate request, forced verification failure, and recovery.
Actual output:

```text
preferences: stage=offering_slots; creates=0
select: stage=awaiting_confirmation; creates=0
confirm: stage=booked; creates=1
repeat: stage=booked; creates=1
another: stage=collecting_preferences; creates=1
afternoon: stage=offering_slots; creates=1
select: stage=awaiting_confirmation; creates=1
confirm: stage=booking_unknown; creates=2
repeat: stage=booking_unknown; creates=2
recover: stage=booked; creates=2
Verified demo appointments: 2
Scripted SDK calls: 10; network calls: 0
```

Offline tests also run the real Streamlit page against FastAPI and the adapter stub, simulating
an HTTP timeout after creation. Retrying confirmation returns the same verified reference and
leaves one event. Scripted interpretations verify application behavior, not live model accuracy.

## Offline mock calendar demo

```bash
uv run python -m scripts.try_mock_calendar
```

This requires no API key, server, or network. It registers a mock calendar for each configured
dentist and seeds the first dentist with fictional busy intervals on the fixed demo date
2026-11-19. It prints occupied periods 09:00–10:00 and 11:00–12:00 in the configured clinic
timezone, an empty result for 12:00–13:00, and a simulated read failure.

`CalendarService.get_busy_intervals(dentist_id, window)` returns sorted busy intervals clipped
to a concrete TimeInterval. Intervals require aware timestamps, normalize to UTC, and include
their start while excluding their end. A busy interval ending at 10:00 does not overlap one
starting at 10:00. Returned intervals may overlap each other; they are not merged. Each known
empty mock calendar is explicitly registered with an empty list; an unmapped dentist or failed
read raises CalendarError instead of returning an empty result.

This read-only demo copies its seed data and performs no writes. An empty result establishes
only that the mock has no busy intervals in that query window; clinic hours, service duration, future
times, and slot spacing are applied by the slot calculator described below. Chat,
Google integration, confirmation, and booking are not exercised by this demo.

## Offline mock creation/read-back demo

```bash
uv run python -m scripts.try_mock_booking
```

Step 5.1 adds standalone mock calendar operations. This demo builds one fictional exact slot,
generates an operation UUID, creates an event, reads it back using that UUID, compares its
details, and repeats creation with the same reference. It requires no credentials or network.
With the current configuration it creates a 09:00–09:30 initial consultation for Dr. Ana Souza
on fixed 2026-11-19 in America/Sao_Paulo (12:00–12:30 UTC). Relevant output:

```text
Busy intervals before creation: 0
Read-back matches requested details: True
Repeated creation returns the same event: True
Busy intervals after repeat: 1
```

`CalendarService.create_event(*, operation_id, slot)` returns an immutable CalendarEvent with
event/operation IDs, service, dentist, exact UTC interval, and active/cancelled status. The mock
creates active events. Repeating an operation with identical details returns the stored event;
reusing it with a different service, dentist, start, or end raises CalendarError without changing
the original. Mock event IDs are derived from the operation UUID. The operation reference is
supplied by backend code before writing; it is separate from the proposal ID used for consent.

`get_event(*, dentist_id, operation_id)` retrieves that event on the requested calendar or
returns None after a successful missing lookup. Unknown calendars and failed reads raise
CalendarError. The existing unavailable_dentists switch applies to busy/event reads, not writes.
Active created events join seeded busy intervals, so later availability searches exclude them.
Events and repeat protection disappear when the mock instance is replaced.

This isolated demo uses raw calendar methods. Active chat reaches them through BookingService,
which composes consent, clinic rules, rechecks, locking, and verification.

## Offline mock write-failure demo

```bash
uv run python -m scripts.try_mock_calendar_failures
```

Step 5.2 adds explicit definite/uncertain creation errors and deterministic one-use mock
failures. Configure `create_failures={operation_uuid: "reject"}` to raise
`CalendarWriteRejected` before storage, or `"response_lost"` to store the event and then raise
`CalendarWriteUnknown`. Configuration is copied, requires UUID keys and one of these two
modes, and affects only the named operation's next new-event creation attempt. Registered
calendar validation and existing-event/conflicting-reuse checks happen first. A normal
same-operation retry after rejection can succeed; after a lost response it returns the
existing event without duplicating it. No automatic retry is performed.

The demo uses independent fictional operations and prints:

```text
Definite failure: CalendarWriteRejected
Read-back after rejection: None
Busy intervals after rejection: 0
Uncertain outcome: CalendarWriteUnknown
Recovered matching active event: True
Same-operation repeat returns recovered event: True
Busy intervals after recovery and repeat: 1
```

Both write errors subclass CalendarError. A rejected call definitely made no new write, but
an event from an earlier attempt may exist (for example, conflicting reuse of a reference).
Unknown means creation may have happened. Read back with the same operation reference before
considering a retry; a read failure cannot establish that the event is absent. The mock's
response_lost mode always stores the event internally, but callers must discover that through
retrieval. The demo checks the exact operation, service, dentist, interval, and active status.
Active chat uses these error distinctions for failure/recovery replies. These isolated simulations
require no credentials, network, or running servers.

## Offline booking-operation verification demo

```bash
uv run python -m scripts.try_booking_verification
```

Step 5.3 adds an immutable BookingOperation: one server-generated operation UUID bound to an
exact BookingProposal, plus in_progress/verified/failed/unknown status and an optional known
event ID. The demo retains this record before submitting a fictional write. A creation response
can save the event ID while leaving the operation in_progress; read-back must still verify it.

`verify_booking_operation(operation, calendar)` retrieves the event using the saved dentist and
operation UUID, then compares operation, dentist, service, exact UTC start/end, active status,
and the event ID if already known. A match returns a new verified record with its event ID.
Missing, mismatched, cancelled, or unreadable events return unknown, preserving the original
proposal and references. A missing lookup is not proof that an uncertain write failed. Every
verification call performs a fresh read, including for previously verified records; a later
failed check returns unknown while retaining the known event ID. The verifier never creates,
retries, or substitutes an event. Caller-owned records are unchanged by verification.

The runnable demo uses separate mocks for normal creation, a forced rejection, and a forced
lost response. Its actual status sequences are:

```text
Normal creation: in_progress -> in_progress -> verified
Rejected creation: in_progress -> failed
Lost response: in_progress -> unknown -> verified
```

The rejected case has zero busy intervals; each other case has one. The demo marks failed
only after a rejected first submission of a fresh operation. A later rejected retry must not
erase an earlier unknown outcome. The schema validates record shape, including an event ID
for verified status; authorization and transition rules remain backend workflow responsibilities.
This verification demo owns its records; BookingService also binds them to conversation state
as described below. Active chat calls the verifier through BookingService without changing the public API.

## Offline guarded booking demo

```bash
uv run python -m scripts.try_guarded_booking
```

Step 5.4 adds `BookingService.execute(state)`. The standalone demo supplies fictional backend
state and a fixed clock, with no Claude, HTTP server, credentials, or network. Actual output:

```text
Pending summary: not_approved
Approved summary: verified
Repeated execution: verified; same operation: True
Competing summary for the occupied slot: slot_unavailable
Busy intervals in selected slot: 1
```

For a new write, the service requires ready_to_book, a proposal matching the exact selected saved offer,
matching service, and answered preferences. Under one local lock for the selected dentist,
it saves a new operation, revalidates clinic/preference rules, rechecks busy intervals,
creates the event, and calls verify_booking_operation. AvailabilityService.is_slot_available
shares candidate validation with find_slots, checks the full exact interval, and reads only
the selected dentist. Offer result limits cannot hide a valid selected slot. The clock is
read after acquiring the lock and again before writing, so waiting or a slow busy read cannot
authorize a slot that has already started.

Operations are retained by proposal UUID before calendar I/O. A verified repeat returns the
known result. An unknown/in-progress repeat only reads back the original operation; it never
submits another write, even if lookup returns no event. A rejected first write is failed;
other calendar errors during creation are uncertain and trigger read-back. Event IDs are
saved before verification, and unexpected later exceptions leave the operation available for
read-only recovery. Draft/history fields remain unchanged; step 5.6 adds direct operation
bookkeeping on the canonical conversation state before calendar I/O, as described below.

Pre-write results distinguish invalid_slot, slot_unavailable, and read_error. These store a
failed operation, and repeated execution of that proposal returns failed: a fresh summary
and approval are required before a new attempt. The service never substitutes another slot.
failed therefore also covers a definite rejection before submission, rather than only a
provider write rejection. not_approved returns without a calendar call or operation allocation.

Threaded offline tests prove overlapping proposals sharing one dentist cannot both create,
same-proposal concurrent calls reuse one operation, and another dentist can proceed independently.
These guarantees require one shared BookingService instance; its locks/records are in memory,
and independent calendar writers are outside its guard. Step 5.6 blocks replacement attempts
using the bound conversation operation. Full-turn serialization is implemented separately
in ConversationService, and callers must pass its canonical state under that turn lock.
API startup injects this guarded service into the active chat flow.

## Offline conversation serialization demo

```bash
uv run python -m scripts.try_conversation_serialization
```

This uses three threads, fictional messages, and a stub LLM. It holds the first conversation's
model call open, submits another turn to that conversation, and allows a separate conversation
to finish before releasing the first. Actual output:

```text
Other conversation finished while first was waiting: True
Same-conversation prompt history lengths: [1, 3]
Second turn received saved service: True
Second turn received actual preceding reply: True
```

The history lengths include the new user message: the first model call sees one message; the
second sees the preceding successful user/assistant exchange plus its new message. The saved
assistant message is the actual backend reply. The demo requires no server, credentials, or
network calls, and makes no calendar writes; it constructs ConversationService in read-only mode.

## Offline conversation operation-binding demo

```bash
uv run python -m scripts.try_booking_operation_binding
```

Step 5.6 adds `ConversationState.booking_operation`, separately from the editable booking
proposal/preferences. BookingService binds its operation to the accepted conversation state
before any calendar I/O and updates that field as creation/verification progresses. It leaves
draft/history fields unchanged. The operation is deliberately retained even if a later step
raises: applying a stale workflow draft must not erase or downgrade a known calendar result.
`_apply_state` therefore applies draft fields only; BookingService owns operation bookkeeping.

Corrections, re-selection, refusal, abandonment, escalation, FAQs, and rejected turns retain
the operation. `clear_booking` clears only the draft. With an in_progress/unknown binding,
BookingService reconciles the original dentist/operation before inspecting any replacement
draft. A missing/read-failed lookup stays unknown and cannot start another write. A verified
binding returns its known result even after withdrawal; it cannot implicitly create another
appointment. A failed operation permits a fresh approved proposal, while the same failed
revision remains terminal. Result details always refer to the retained operation's proposal.

The demo forces read-back failure after a fictional creation, clears the draft, proposes a
different free time, and then restores reads. Actual output:

```text
Initial attempt: unknown
Draft cleared; operation retained: True
Replacement attempt: unknown; same operation: True
Creation calls while unresolved: 1
Recovered original appointment: True
Total creation calls: 1
```

Refusal/abandonment replies with a retained result say that an existing appointment was not
cancelled, or that the earlier attempt still needs verification. They do not claim that
discarding a draft undid a calendar action. Active chat now includes the backend operation in
model snapshots and adds the guarded outcome/new-request routing described above.
All state/operation records remain in memory, and the demo uses no network or real calendars.

## Offline slot calculation demo

```bash
uv run python -m scripts.try_availability
```

This also requires no credentials, server, or network. It uses the first configured service
and its first eligible dentist, a fixed clock/date, and a fictional busy period 08:30–10:00.
With the current clinic configuration, it prints these 30-minute consultation alternatives:

```text
2026-11-19 08:00-08:30
2026-11-19 10:00-10:30
2026-11-19 10:15-10:45
```

The explicit demo policy in [config/scheduling.yaml](config/scheduling.yaml) searches the next
30 clinic-local dates including today, uses a 15-minute grid anchored at each day's opening,
and returns at most three options across all eligible dentists. Options are sorted by start
instant and then dentist ID. Alternative options may overlap each other; none is reserved.
An exact requested start is checked as given, including an off-grid time. A broad time window
filters grid starts without rounding or changing the patient's bounds. Named periods and time
bounds constrain appointment starts; the full configured service duration must fit clinic hours.

Only strictly future starts without busy overlap are returned. Closed days are skipped.
An explicit any dentist searches only providers configured for that service. Past or partly
out-of-horizon date ranges raise SlotSearchError without silent trimming; no matching slots
returns [], while a failed required calendar read raises CalendarError without partial offers.
Time calculations use UTC instants and the configured clinic timezone for local preferences.
The returned AppointmentSlot values carry service ID, dentist ID, and an exact TimeInterval.
Chat uses the same calculator, then resolves selections and records approval of exact saved
summaries. Guarded calendar writes from chat remain later work.

## Setup

Requirements: Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --frozen         # install the exact dependencies recorded in uv.lock
cp .env.example .env     # then add your Anthropic API key
```

The key comes from the [Claude Console](https://platform.claude.com) (Settings → API Keys).
`.env` is git-ignored. Model and effort can be changed there too (see `.env.example`).

The code defaults to `claude-opus-5-5` with `low` effort. The saved live evaluations used
`claude-sonnet-5-5` with `medium` effort; to use that same configuration, add these lines
to `.env`:

```dotenv
LLM_MODEL=claude-sonnet-5-5
LLM_EFFORT=medium
```

No model comparison has been performed. Never copy the API key into committed files.

## Run the chat

Two terminals, from the repo root.

**1. API** (the log lines for each message appear here):

```bash
uv run uvicorn app.main:app --reload
```

**2. Chat page:**

```bash
uv run streamlit run frontend/streamlit_app.py
```

Open http://localhost:8501 and chat. Things to try:

- "Vocês abrem no sábado?" (answered from the config)
- "How much is a cleaning?" (no prices in the config: says it doesn't know)
- "Quero marcar uma limpeza" (collects missing service/dentist/date/time preferences)
- "Quero uma consulta amanhã de manhã com a Dra. Ana" (shows checked demo options)
- "A segunda opção" (after offers: stores that exact choice and shows its summary)
- "Sim, confirmo esses dados" (after the summary: rechecks, creates, and verifies a demo event)
- "Não quero esse agendamento" (declines the pending summary or abandons the new-booking draft)
- "Meu dente dói e o rosto inchou" (directs to the emergency phone, no diagnosis)

Restart the API to load the new startup wiring. Demo calendars start empty, so these results
are fictional; the standalone demos use their own seeded busy intervals. You can correct
preferences and get fresh offers, or select a saved option. Replying "book option 1" selects it
and asks for confirmation without reserving or creating anything. A subsequent clear "yes"
can authorize that exact demo event. Success requires read-back verification. Ask explicitly for
another separate appointment to start a fresh draft afterward. Restart the no-reload debug API
to load the new structured schema.

"New conversation" in the sidebar starts a fresh chat (a new `conversation_id`). The server keeps
the history in memory by default. Set `CONVERSATION_DATABASE_URL` to keep it across API restarts.
If the API runs elsewhere, set `CHAT_API_URL` (default `http://localhost:8000`).

To chat while stepping through the backend, follow [the debugger walkthrough](docs/debugging.md).
Streamlit chat requests wait at breakpoints without a timeout.
Keep the API running without `--reload` so its in-memory conversation survives
between turns. The local VS Code compound starts the debug API and Streamlit together.
If a request fails, the API terminal contains the underlying error; Streamlit shows the public
503 response. See the walkthrough's troubleshooting notes. Claude receives an SDK-transformed
schema; returned decisions still undergo full Pydantic validation.

## Check a Google test calendar in Streamlit

Create a private secondary calendar for a fictional dentist in Google Calendar. Add a timed
**Busy** event during clinic hours and leave the guest list empty. Use the clinic timezone
(`America/Sao_Paulo`) for the event. The same Google account can own all the test calendars.

In a Google Cloud project, enable the Calendar API and create a **Web application** OAuth
client. For an External app in Testing, add the calendar owner's Google account as a test user.
Use `http://localhost:8000/google-calendar/oauth/callback` as the authorized redirect URI.
Put `GOOGLE_CALENDAR_CLIENT_ID` and `GOOGLE_CALENDAR_CLIENT_SECRET` in your local `.env`.
If you use a different localhost port, update the authorized URI and
`GOOGLE_CALENDAR_REDIRECT_URI` together, along with the frontend's `CHAT_API_URL`.
See [Google's web OAuth setup](https://developers.google.com/identity/protocols/oauth2/web-server).

Run these commands in two terminals. Turning off API access logging keeps callback query
parameters out of the terminal.

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --no-access-log
uv run streamlit run frontend/streamlit_app.py --server.address localhost
```

1. Open **Google Calendar** from the Streamlit sidebar. Click **Connect Google Calendar**,
   then **Continue to Google**. Sign in and allow calendar listing and free/busy lookup.
2. Return to the original tab and click **Refresh connection**. Pick a dentist and a secondary
   test calendar, then click **Save assignment**.
3. Pick a service, date, and exact start time. **Check availability** displays Google's busy
   intervals during clinic hours and whether the appointment fits. With a 10:00–11:00 busy
   block, a 10:00 cleaning should be unavailable. Try 11:00 to check the endpoint boundary.
   If the date falls in the next month, use the right arrow at the top of the date picker
   to switch months.

The Google connection and assignments are temporary and belong to the current Streamlit session
and API process. After token expiry, sign in again in the same tab to recover assignments for
calendars still accessible to that account. **Disconnect** clears the local connection and
assignments. Patient chat uses mock calendars by default.

## Book a fictional appointment on a Google test calendar

Copy the exact calendar IDs from Google Calendar's settings for your three owned secondary
test calendars. Add the dentist-to-calendar map to your local `.env`, using your own IDs:

```dotenv
GOOGLE_CALENDAR_TEST_CALENDARS='{"ana":"ana-test@group.calendar.google.com","bruno":"bruno-test@group.calendar.google.com","carla":"carla-test@group.calendar.google.com"}'
```

Restart the localhost API to load the map. In Streamlit, open **Google Calendar**, click
**Connect Google Calendar** and **Continue to Google**, and approve calendar listing, free/busy,
and event access for owned calendars. Then return to the original tab and click **Refresh
connection**. The page displays the configured assignments. Remove the map and restart the API
to return chat to mock mode.

From the same tab, open chat and select **New conversation**. Request a fictional appointment,
select an offered slot, confirm the exact summary, and ask again for the recorded outcome.
Look on the assigned Google test calendar for the single **Big Smile Clinic demo appointment**
matching the verified start and end. If the OAuth token expires, reconnect in the same
Streamlit tab to preserve the conversation while the API process is running.

Say **“Show my demo bookings”** to recover active app-created bookings from the configured
Google test calendars, including bookings from earlier API processes. After a restart,
restore the Google connection first. Each result includes its **DEMO-…** reference.

Say **“Cancel DEMO-…”** to select a recovered booking, or **“Cancel that booking”** for the
current verified booking in the same chat. Check the appointment summary and reply
**“Yes, cancel that booking.”** The app reports success after checking that Google shows
the exact event as cancelled or absent. You can ask for the result again.

### Save the local Google connection

For the single-operator Linux or WSL demo, add this to your local `.env` and restart FastAPI:

```dotenv
GOOGLE_CALENDAR_REFRESH_TOKEN_FILE=~/.local/state/dentist-chatbot/google-connection.json
```

Click **Connect Google Calendar** again and complete Google consent once to save the connection.
FastAPI stores the refresh credential and a binding to the configured OAuth client and
test-calendar map in an owner-only file outside the repository. During a session, access renews
automatically. After restarting either server or opening a new tab, open **Google Calendar**
and click **Restore saved Google connection**. **Disconnect** forgets the saved credential and
disconnects the tabs using it. Keep this mode on localhost. Chat and booking operation state
still live in API memory.

With an External app in Google's Testing mode, consent must be renewed when the refresh token
expires after seven days or if access is revoked. [Google OAuth token expiration](https://developers.google.com/identity/protocols/oauth2/#expiration)

The booking adapter and the Streamlit-to-API flow can be exercised offline with
`uv run pytest -q tests/test_google_calendar_client.py tests/test_google_chat_booking.py`.
These tests stub Google and Claude and require no OAuth credentials.

## Call the API directly

With the API running, open http://localhost:8000/docs (Swagger), or:

```bash
curl -X POST http://localhost:8000/chat -H "Content-Type: application/json" \
  -d '{"conversation_id": "demo-1", "message": "Vocês abrem no sábado?"}'
```

The client sends only the conversation id and the new message. Reusing the same id continues
the conversation. Responses: `200` with the reply, `422` for an invalid body (e.g. a blank
message), `503` if Claude is unavailable or returns an unusable decision. `GET /health`
reports that the local API is running; it does not check Claude availability.
Handled search validation, no-slot, and mock-calendar read failures return `200` with an honest
chat reply, preserve the accepted preferences, and clear old offers. They remain distinct from
an unusable model decision. With no protected operation it returns `503`; with a protected
operation it returns the recorded status without accepting the failed turn or writing again.

## Development

```bash
uv run pytest            # run tests (offline: no network, no API key)
uv run ruff check .      # lint
uv run ruff format --check .  # verify formatting without changing files
```

The V1 release has 64 offline tests. To apply formatting, use `uv run ruff format .`.

To try a single Claude call without the API server (needs credentials; incurs API usage):

```bash
uv run python -m scripts.try_claude
```

## V1 behavior evaluations

Run the fictional patient scenarios in [evals/v1-cases.yaml](evals/v1-cases.yaml) against the
live model selected by `.env`:

```bash
uv run python -m scripts.eval_v1
```

This makes 13 paid API calls across 10 scenarios when all calls succeed. It runs the real
`ConversationService`, system prompt, and Claude adapter directly; no API or chat server is
needed. It is separate from the offline test suite.

Each run writes a new JSON report under `evals/results/`, including the fictional messages,
replies, criteria, rendered system prompt, model settings, returned models, tokens, and latency.
Use `--output path/to/new-report.json` to choose a path; existing reports are never overwritten.
Completed cases are saved as the run progresses.
Runs on the current development code use the mock-backed V2 chat flow. New reports declare
mock mode, initially empty per-dentist calendars, and the demo scheduling policy; historical
reports remain unchanged. Use the v1.0 checkout described above to reproduce released V1 behavior.

**A completed API call is not a passing evaluation.** Read every conversation against both
the shared criteria and the case-specific criteria. Record pass/fail with a reason in a
companion review document, referencing the report and case id. API failures are execution
errors; dependent turns are skipped, and the command exits with a nonzero status. The JSON
review fields stay `pending` until someone explicitly grades them.

[Historical reviews](docs/v1-evaluation.md) preserve the original replies, prompt versions,
and recorded judgments, including subjective brevity findings. These are small learning
experiments, not a model ranking. The later escalation work has separate, explicit checks
and final evidence below; earlier reports were not rewritten to reflect later fixes.

## V2 mock-booking interpretation evaluations (opt-in)

```bash
uv run python -m scripts.eval_v1 --cases evals/v2-mock-booking-cases.yaml
```

The runner makes paid live LLM calls against 42 fictional turns in English and Portuguese.
Each case uses a fresh mock calendar and a fixed clinic clock. Cases cover booking, repeats,
refusal, time corrections, unavailable and ambiguous dates, incompatible dentists, emergency
handling, and verified cancellation. The report checks accepted preferences, workflow state,
booking and cancellation status, operation identity across turns, and actual calendar write
counts. A mismatch or an unavailable interpretation makes the runner fail. Review the
transcripts against the functional criteria as well. The [V2 release review](docs/v2-evaluation.md)
records the automated results and functional transcript review for all nine cases.

## LLM-based escalation

Each message makes one Claude call returning `escalation` (`none`, `urgent`, or `emergency`),
`language` (`pt` or `en`), and a normal `reply`. Pydantic validates this internal response.
The public `/chat` contract is still just `conversation_id` and the final reply.

For `none`, the patient sees a generated answer or a backend preference/availability reply.
For `urgent` or `emergency`, the backend
uses [config/escalation.yaml](config/escalation.yaml), with emergency contacts from
`clinic.yaml`. This guidance is also the reply saved in conversation history. It tells the
patient where to seek help; nobody is automatically called or notified.

Recognition is performed by Claude using the current message and history; no keyword
matching or second classification call is used. Invalid decisions, refusal, or API failure
produce HTTP 503 unless a protected booking supplies the status fallback described above. That
fallback does not interpret the latest message. Recognition depends on Claude being available and
classifying correctly. See [the design and results](docs/v1-escalation.md).

Run the separate contextual escalation scenarios (14 paid calls across 12 scenarios):

```bash
uv run python -m scripts.eval_v1 --cases evals/v1-escalation-cases.yaml
```

The report includes each structured `decision` and an `escalation_check` comparing it with
the expected level declared before the run. The command exits nonzero for a level mismatch
or execution error. These exact checks are separate from reviewing the full reply; its
review stays pending until recorded.

The [final escalation report](evals/results/v1-llm-escalation-final-sonnet-medium.json)
matched all 14 expected decisions across 12 scenarios in one Sonnet/medium run, with no
execution errors. It includes negation, resolved past symptoms, unresolved conversation
context, English/Portuguese replies, and instructions attempting to suppress escalation.

## Known limitations

- Chat handles fictional appointments in mock calendars or opt-in Google test calendars.
  Google mode can recover active demo bookings by reference. Mock cancellation applies to the
  current verified booking in the same chat and API process. V3 demo profiles support
  [rescheduling](docs/v3-scope.md#reschedule-a-demo-appointment).
  Offers are unreserved snapshots, and the exact selected slot
  is rechecked before creation. There is no offer-age TTL.
- Single-process locks coordinate shared services only. Restarts lose all mock events and
  operation tracking; there is no durable recovery or protection against external writers.
- History belongs to one API process and disappears on restart. It has no length cap or
  expiration. "New conversation" changes the id; it does not delete the previous server history.
- Escalation recognition depends on Claude and may be incorrect. The fixed templates are
  learning examples, not clinically validated policies. Nobody is automatically notified.
- Authentication, rate limiting, durable storage, and patient-data retention/deletion workflows
  are outside V1. Use fictional data for this local learning demo.
- Clinic details and phone numbers are fictional. Model comparisons, repeated-run reliability
  measurements, and remaining style refinements are follow-up work.
