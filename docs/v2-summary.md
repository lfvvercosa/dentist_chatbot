# V2 implementation and architecture

V2 is the scheduling release for the fictional Big Smile Clinic assistant. The annotated
`v2.0` tag resolves to commit `18f52c4`, with package and API version `2.0.0`. This summary
describes that tagged checkout. It retains the V1 Streamlit chat, clinic FAQs, and bilingual
escalation guidance, then adds checked appointment offers, explicit confirmation, verified
booking, and cancellation. Mock calendars are the default. Dedicated Google test calendars
are available through an opt-in local setup.

## Architecture

V2 uses ordinary Python to make the scheduling rules and state transitions visible. Claude
interprets what the patient said. Python decides which changes to accept, when to call the
calendar, and what outcome to report. Every HTTP request completes one turn. The next message
continues from the state the server saved for that conversation.

```mermaid
flowchart TD
    UI[Streamlit] --> API[FastAPI POST /chat]
    API --> CS[ConversationService]
    CS -->|1. Interpret message| LLM[ClaudeClient returns a validated LLMResult]
    CS -->|2. Plan turn| SW[SchedulingWorkflow returns a TurnOutcome]
    SW -->|Search for offers| AV[AvailabilityService]
    AV --> CAL[CalendarService mock or Google]
    CS -->|3. Complete turn| BT[BookingTurnService]
    BT -->|Guard and verify calendar action| BS[BookingService]
    BS --> CAL
    BT -->|Final reply and state| CS
```

| Location | Responsibility |
| --- | --- |
| `frontend/` | Streamlit displays messages, submits the latest message with a conversation ID, and provides a separate Google Calendar setup and preview page. |
| `app/main.py` and `app/api/` | FastAPI startup loads configuration and wires the services to one shared calendar adapter. Routes validate requests, check the local Google session in test mode, and translate application errors into HTTP responses. |
| `app/core/` and `config/` | Pydantic validates clinic and scheduling YAML at startup. Configuration provides the clinic timezone, hours, services, durations, eligible dentists, escalation guidance, and search policy. `Settings` loads runtime values from the environment and local `.env`. |
| `app/schemas/` | Pydantic models define the HTTP bodies, Claude's structured output, internal conversation state, appointment proposals, calendar records, and operation records. Cross-field validators enforce rules such as requiring an option number for a `set` selection. |
| `app/llm/` and `app/prompts/` | `LLMClient` defines the provider boundary. `ClaudeClient` uses the Anthropic SDK and returns a provider-neutral `LLMResult`. The prompt combines validated clinic facts with current workflow state. |
| `app/services/conversation.py` | `ConversationService` owns server-side history, state, and the per-conversation lock. It reads the saved state, runs interpretation and scheduling, applies approved changes, and stores the actual reply returned to the patient. |
| `app/services/scheduling.py` and scheduling helpers | `SchedulingWorkflow` returns a `TurnOutcome` with a proposed draft, a reply, and any action to perform. `PreferenceResolver` merges corrections, `AvailabilityService` computes slots, and the selection and confirmation helpers bind choices to saved offers and summaries. |
| `app/services/booking*.py` | `BookingTurnService` carries out the planned booking, lookup, or cancellation action and turns its result into the next chat stage and reply. `BookingService` owns guarded calendar execution and operation tracking. Verification and reply functions handle exact read-back and localized wording. |
| `app/services/calendar.py` and `google_calendar*.py` | `CalendarService` defines busy reads, event writes, and event retrieval. The mock and Google adapters implement those operations. Google setup handles OAuth, calendar assignment, authorization, and the preview. |

## Data and authority boundaries

`POST /chat` accepts `{"conversation_id": "demo-1", "message": "I need a cleaning"}` and
returns `{"conversation_id": "demo-1", "reply": "…"}`. The client sends the new message on
each turn. `ConversationService` keeps the history in memory under the conversation key. In
Google test mode, the API scopes that key to the authorized Streamlit session.

Each model request includes the text history, validated clinic facts, and a fresh snapshot of
the draft, offers, pending summary, recorded operations, calendar mode, and clinic clock. The
Claude adapter sends a JSON schema derived from `AssistantDecision`, checks the model's stop
reason, and validates the returned JSON against the full Pydantic model. `AssistantDecision`
contains the language, intent, escalation level, reply text, and proposed updates. An update
such as `{"action": "set", "option_number": 2}` describes the model's interpretation. Python
checks what option 2 means against the saved offers for that conversation. The same model call
interprets requests and recognizes possible escalation.

`ConversationState` holds accepted messages, the current stage, preferences, offered slots and
their check time, the selected slot, and pending booking or cancellation summaries. Scheduling
proposes changes on a detached draft. `ConversationService` applies eligible draft fields to the
accepted state. The booking operation and verified booking history are tracked separately, so a
draft correction or abandonment cannot erase a calendar attempt or cancel an existing event.

| Identifier | What it identifies |
| --- | --- |
| `conversation_id` | The chat and its server-side state. |
| `proposal_id` | One exact booking or cancellation summary. A fresh summary has a fresh ID. |
| `operation_id` | One calendar booking attempt, recorded before calendar I/O. Its UUID supplies the stable public `DEMO-…` reference. |
| `event_id` | The provider's calendar event. A verified operation requires an event ID. Google derives its event ID from the operation UUID. |

## Booking, turn by turn

1. **Collect preferences.** A booking needs a service, a specific or explicitly unrestricted
   dentist, a date or inclusive date range, and a time, period, or explicit “any time.” The app
   asks one missing-detail question at a time in service, dentist, date, and time order. It
   retains unrelated preferences when applying a correction and checks dentist eligibility,
   ambiguous values, and elapsed dates or times against the clinic clock.
2. **Search and offer slots.** `AvailabilityService.find_slots()` combines the requested
   preferences with clinic hours, service duration, dentist eligibility, and calendar busy
   intervals. The release uses `America/Sao_Paulo`, a 30-day horizon including today, a
   15-minute grid anchored at opening for broad searches, and up to three offers across all
   eligible dentists. Exact starts are checked as requested. The full duration must fit
   clinic hours. Intervals are compared in UTC with an inclusive start and exclusive end.
   Invalid searches, unavailable slots, and calendar read failures get distinct replies.
3. **Select one saved offer.** “Option 2” resolves against the saved list as shown, without
   reordering it. Python saves the exact appointment in an immutable `BookingProposal` and
   displays its details in `awaiting_confirmation`. A selection, including “book option 2,”
   ends this turn with a confirmation question.
4. **Accept confirmation on a later turn.** `SchedulingWorkflow` checks for a clear approval
   tied to the exact saved proposal, with the same complete preferences and a future start.
   A correction requires a fresh summary. A refusal or abandonment discards the draft. An
   unrelated FAQ preserves it. Escalation takes priority, clears pending authorization, and
   returns configured guidance. `ready_to_book` means the patient has authorized the write.
5. **Recheck and attempt the write.** `ConversationService` calls `BookingTurnService.complete()`
   with the accepted turn. That service calls `BookingService.execute()`. Under the dentist's
   lock, `BookingService` binds a `BookingOperation` to the conversation, revalidates the exact
   slot, and rechecks availability before creation. A slot that became busy or expired gets
   fresh offers and requires another selection and confirmation.
6. **Verify and report.** The backend reads the event and compares the operation ID, dentist,
   service, exact interval, active status, and any known event ID. A match permits the `booked`
   stage and a backend-rendered success reply with a stable demo reference. `BookingTurnService`
   maps other outcomes to the next chat stage and reply. `ConversationService` stores that
   final reply alongside the patient's message.

### Failure, retry, and a separate appointment

`in_progress` records a registered attempt. `failed` records a definite first-attempt failure,
such as rejection before submission. `unknown` covers a write that may have happened or an
event that could not be verified. A missing event, a mismatch, a cancelled event, and a failed
read all leave an uncertain creation unresolved. Follow-up checks use the same operation and
perform read-back only. A repeat after verified success returns the recorded result. A definite
failure permits another attempt through a fresh proposal and approval.

After a verified booking, an explicit request for a separate appointment can archive the prior
record in `completed_bookings` and start a fresh draft. The workflow requires the current
operation ID, validates the new preferences first, and handles slot selection and approval on
later turns. An uncertain booking or cancellation must be resolved before starting another
appointment from that state.

An unusable model decision normally returns HTTP `503`. If a protected operation is already
recorded, the app can return its known backend status in the last accepted language. That
fallback skips new calendar I/O and leaves the failed message out of accepted history.

For isolated tests, `ConversationService` can be constructed in read-only mode by omitting
`BookingService`. A valid confirmation then stops at `ready_to_book`. The released API and
the evaluation runner both supply the booking dependency.

## Calendar modes, recovery, and cancellation

- **Mock mode.** FastAPI startup gives availability and booking the same `MockCalendarService`.
  Each configured dentist starts with an empty calendar. Created active events affect later
  busy reads. Tests can simulate busy reads failing, definite rejection, and a lost response
  after successful creation. Mock cancellation targets the current verified booking in the
  same chat.
- **Google test mode.** Local OAuth and `GOOGLE_CALENDAR_TEST_CALENDARS` opt chat into Google.
  The map assigns one distinct, owned secondary calendar to each configured dentist. The
  adapter uses free/busy results as input to the same clinic slot rules. Demo events use a
  fixed fictional title, private operation, dentist, and service metadata, and exact times.
  They are created without guests or default reminders, using `sendUpdates=none`. The setup
  page also supports a read-only availability preview. An optional owner-only refresh file
  outside the repo lets the operator restore the Google connection in a fresh session.
  [Local setup and saved connection](../README.md#book-a-fictional-appointment-on-a-google-test-calendar)
- **Demo lookup.** After an authorized Google connection is available, “Show my demo bookings”
  lists active app-created events from the configured calendars. The adapter identifies them
  using their event IDs and private metadata and excludes unrelated busy fixtures and cancelled
  events. This works across API restarts because the demo events live in Google Calendar.
  The lookup recovers booking records from those events. Conversation history and pending
  approvals remain process-local.
- **Cancellation.** A request identifies an existing verified booking, then Python issues a
  separate cancellation summary with a fresh ID. A later confirmation of that summary is
  required. `BookingService` uses the same per-dentist lock and records uncertainty before
  submitting a cancellation. Google rechecks the exact event on the owned test calendar and
  issues a conditional delete with `If-Match`, using the event's ETag. Verified cancellation
  requires a fresh read showing the event cancelled or absent. An uncertain outcome is checked
  by reading the same record. [Google integration and acceptance evidence](v2-scope.md#google-calendar-phase)

## Verification

The clean `v2.0` checkout passed **761 offline tests**, Ruff lint and formatting, FastAPI and
Streamlit smoke checks, and the scripted HTTP booking demo. These tests cover consent guards,
state and calendar isolation, concurrent attempts, busy slots, provider failures, repeat
requests, and Streamlit integration with stubbed providers. The offline demo creates two
verified mock appointments, including recovery after a forced read-back failure. [Offline demo](../README.md#offline-complete-mock-chat-demo)

The opt-in release evaluation used live Claude Sonnet 5.5 at medium effort with fresh mock
calendars and a fixed clinic clock. All **nine** English and Portuguese scenarios passed across
**42 turns** and **205 automated checks**. The first run exposed a refusal that Claude
recognized but classified as `other`, leaving the old draft in the backend. The fix allowed
an exact, bound refusal to clear the draft regardless of that classification. The rerun passed.
Separate live Google checks covered occupied and free slots, verified creation, lookup after
restart, and verified cancellation. [Live evaluation](v2-evaluation.md)

## Limitations

- **Process-local state and concurrency.** Per-conversation locks serialize whole turns, and
  per-dentist locks serialize guarded calendar actions within the running API process. Different
  conversations and dentists can proceed independently where their locks permit. A restart or
  reload clears history, pending approvals, operation tracking, and mock events. History and
  lock registries are retained for the process lifetime. A new conversation creates another
  key and leaves the earlier state in memory.
- **Availability is a snapshot.** Offers have no time-based expiry or reservation. The
  booking-time recheck reduces races within the process. Other workers or external Google
  writers can still change the calendar between the check and the write. The guarantees are
  scoped to one local process and the saved operation, without general request deduplication
  or exactly-once delivery across restarts.
- **Google recovery is limited to demo events.** Lookup can recover existing active events,
  while an interrupted workflow or uncertain operation may require manual review after restart.
  OAuth authorizes the local calendar operator. Demo references and conversation IDs provide
  identifiers. Patient identity verification, authenticated patient access to records, and
  rescheduling are outside the release scope.
- **Model and clinical limits.** Structured validation checks the shape of Claude's output.
  Accurate interpretation of intent, corrections, consent, and escalation still depends on the
  model. The live evidence covers the tested cases and configuration. Some Portuguese replies
  still show English service labels from the clinic configuration. Escalation guidance is
  fictional and unvalidated for clinical use. The bot gives administrative guidance and directs
  patients to configured contacts. Emergency notification is outside its scope.
- **Local demo scope.** Use fictional data and dedicated test calendars. Production patient use
  would require authentication, data retention and deletion controls, monitoring, and durable
  business records. LangGraph, PostgreSQL, and multi-agent orchestration belong to V3. WhatsApp,
  background queues, deployment, and operational reminders belong to later work.

See the [V2 scope and acceptance checklist](v2-scope.md), [V2 decisions](v2-decisions.md),
and [four-version roadmap](../documents/02_FOUR_VERSION_ROADMAP.md) for the implementation
record and planned follow-up work.
