# V2 — Scheduling Scope and Acceptance Checklist

**V2 is complete at `v2.0` with package and API version `2.0.0`.** The November 16 decision
kept scheduling in ordinary Python for V2. V3 introduces LangGraph first, followed by PostgreSQL
and multi-agent orchestration. This restores the sequence in the roadmap, project context,
architecture handoff, README, CLAUDE.md, and V1 decisions. It supersedes the LangGraph-in-V2
proposal recorded in `c2708cc`; that proposal did not add any application functionality.

### Implementation progress

- **Milestones 1–4 implemented:** typed in-memory state, validated intent and configured
  service/dentist/date/time preferences, localized missing-detail questions, checked mock
  offers, exact saved selection/summary revisions, bound confirmation, refusal, and abandonment.
- **Milestone 5 complete for the guarded mock journey:** calendar creation/read-back with
  stable operation UUIDs; definite/uncertain failures; exact verification; per-dentist booking
  and per-conversation turn locks; independent canonical operation binding; chat creation,
  truthful backend outcome replies, recovery, and explicit separate-appointment requests.
  API startup and the evaluation runner now inject one shared BookingService and mock calendar.
- **Evidence:** offline tests cover real HTTP/Claude-adapter plumbing with scripted SDK output,
  actual Streamlit retry after a lost HTTP reply, competing threads, stale availability,
  lost creation responses, unreadable/mismatched verification, repeated approval, and new drafts.
  `scripts.try_chat_booking` demonstrates two verified demo events with uncertain-result recovery
  and no network. Offline PT/EN decisions are scripted. Milestone 7 adds live interpretation evidence.
  Milestone 5 verification: **730 offline tests**, Ruff lint/format, whitespace checks, and the
  complete mock-chat demo pass.
- **Milestone 6 live verified:** the Streamlit setup page connects to Google using desktop-browser
  OAuth, assigns a secondary calendar to a dentist, and previews availability using Google
  free/busy data and the existing scheduler. A live Streamlit check confirmed an occupied slot
  and availability at the end of the same busy block on Ana's test calendar. The developer
  completed the remaining assignment and Cleaning checks. Opt-in Google test booking is
  wired through Streamlit, FastAPI, and the existing BookingService. Offline tests exercise
  that route with Google and Claude stubbed. The first guarded live booking was verified
  in chat and found on the assigned Google test calendar. Cancellation advanced to a separate
  confirmation flow. A live read recovered an existing booking after a restart, and a later
  live Streamlit run verified cancellation of a separate booking.
  **753 offline tests**, Ruff lint and formatting, and whitespace checks pass.
- **Milestone 7 complete.** The [live evaluation](v2-evaluation.md) passed all nine fictional
  English and Portuguese scenarios after fixing how the workflow handles a refusal of the
  exact pending booking. A clean checkout passed **761 offline tests**, Ruff lint and formatting,
  API and Streamlit smoke checks, and the scripted end-to-end mock booking demo.

The dated foundation sections below describe behavior at each implementation slice, including
historical read-only stages. **The current milestone-5 section supersedes their pending-work
statements.** Omitting ConversationService's optional BookingService dependency still selects
read-only construction for foundational tests/demos. The evaluation runner and default API use
mock calendars. Google mode requires an authorized setup session header and uses the same
chat request and response bodies.

V1 remains available at `v1.0` (`50cc705`), with package and API version `1.0.0`
and 64 release tests.

## Goal

Retain the V1 Streamlit interface and FastAPI chat contract while adding an explicit Python
scheduling workflow that can book a new appointment through a CalendarService. Start with
an in-memory mock, then demonstrate the same journey against dedicated Google Calendar test calendars.

The patient supplies preferences, sees checked slots, selects one, confirms its exact details,
and receives a success reply only after the backend creates and verifies the calendar event.

V2 continues in this codebase on `main`. The completed V1 snapshot remains at `v1.0`
(`50cc705`, package/API `1.0.0`). No separate `v2/` application is needed.

## Retain from V1

- Streamlit remains a thin HTTP client, including its new-conversation action.
- `POST /chat` accepts `conversation_id` and `message`, returning `conversation_id` and `reply`.
  Slot selection and confirmation happen through chat; new frontend controls are unnecessary.
- ConversationService remains the channel-independent application entry point.
- Claude uses the official SDK through our provider-neutral LLMClient boundary.
- FAQs use validated clinic facts; replies support Portuguese and English.
- Claude returns a validated contextual escalation decision; backend code selects configured
  guidance. There is no keyword-based symptom detector.
- Ordinary tests stay offline. Credentials and personal `temp/` notes remain untracked.

## Proposed release boundary

| Topic | V2 proposal | Reason |
|---|---|---|
| Patient journey | Create new, single appointments; one active booking draft per conversation | Keeps the first workflow understandable |
| Orchestration | Ordinary Python functions with explicit stages and allowed transitions; no LangGraph | Learn the scheduling rules before introducing a workflow framework |
| State | Typed, in-memory conversation state keyed by `conversation_id` | Track transactional fields explicitly before graph migration and durable storage in V3 |
| Extraction | Validated intent and appointment preferences, including corrections and missing details | Avoid repeatedly inferring transactional state from chat text |
| Calendar | One CalendarService contract; mock first, Google adapter afterward | Separate workflow rules from provider behavior |
| Scheduling facts | Existing configured services, eligible dentists, durations, hours, and timezone | Prevent invented operational rules |
| Calendar layout | A dedicated test calendar for each enabled dentist | A busy interval then identifies which dentist is occupied |
| Patient identity | Generated demo booking reference; no identity verification, phone, or email required | V2 demonstrates scheduling using fictional data |
| Booking authority | Backend validates proposals and gates all calendar writes | An LLM decision alone cannot authorize a booking |
| Runtime | One local API process; serialize turns per conversation and booking attempts per dentist | Bound concurrent actions without distributed infrastructure |

The mock now uses separate calendars per dentist and generated demo booking references.
The Google adapter must preserve this layout. A calendar event is the V2 booking record; in-memory conversation state
records workflow progress and is not a durable appointment database.

## Why Python first, LangGraph in V3

V2's bounded scheduling journey can be expressed with typed state, ordinary functions, and
conditional transitions. Learn and test preference collection, slot search, confirmation,
availability rechecking, verification, and duplicate protection in that form first. Those
booking rules must be implemented with or without a workflow framework.

At the start of V3, migrate the working flow into LangGraph while preserving its behavior
and tests. Compare the Python and graph implementations before adding PostgreSQL checkpoints,
business records, and restart recovery, then introduce multi-agent orchestration. Keep each
learning step separate. V2 has no graph checkpoints, database, or autonomous tool loop.

## Request flow and responsibilities

```text
Streamlit -> POST /chat -> ConversationService -> Python scheduling workflow
                                                  |
                            LLMClient -> Claude -> validated interpretation
                                                  |
                            escalation -> configured guidance; no booking write
                            FAQ        -> grounded answer
                            scheduling -> validate preferences and workflow state
                                                  |
                                      CalendarService (mock / Google)
                                                  |
                                  save actual reply and conversation state
                                                  |
                            ConversationService -> API response -> Streamlit
```

Claude interprets language: intent, requested service/dentist, dates, corrections, and whether
the latest message clearly confirms the pending offer. Code checks configured IDs, resolves
allowed transitions, calculates slots, and executes calendar operations. Structured output
validates shape; it does not prove that the interpretation or confirmation judgment is correct.

Start by extending the existing combined interpretation/escalation response rather than
adding a separate classifier call. The adapter's internal schema can evolve without adding
fields to the public chat API. Keep SDK-specific objects inside the adapter.

ConversationService keeps one typed state per conversation in its `_states` dictionary,
containing accepted messages and scheduling fields. Evolve that state without duplicating
histories. Keep per-turn input and unvalidated proposals separate from accepted preferences.
Each HTTP request runs a bounded portion of the workflow and returns a reply. When more
patient input is needed, save the pending stage and end the request; continue from the saved
stage on the next message. A request does not remain open while waiting for confirmation.

Failed interpretation must preserve accepted history and preferences, as it does today.
Validate proposals before applying state updates, and test failure followed by the next
request. Preserve calendar operation/outcome even if a later step
fails. Retrying the workflow must never erase a write attempt or bypass duplicate protection.

Calendar methods are tools: ordinary typed functions called by workflow functions after
validation. Start with controlled dispatch from structured proposals, without an autonomous
tool loop or a second agent. Python code manages transitions; CalendarService performs I/O.

Conceptual routes across turns, not a fixed implementation schema:

```mermaid
flowchart TD
    A[New message and saved state] --> B[Claude interpretation and validation]
    B --> C{Route in code}
    C -->|Escalation| D[Configured guidance; clear pending authorization]
    C -->|FAQ| E[Grounded reply; preserve draft]
    C -->|Booking details| F[Validate and merge preferences]
    F -->|Missing or ambiguous| G[Ask a follow-up]
    F -->|Complete| H[Read availability and offer slots]
    C -->|Slot selection| I[Validate stored candidate; summarize; ask confirmation]
    C -->|Clear confirmation of pending summary| J[Guard; recheck; create using operation reference]
    J --> K[Retrieve and verify event]
    K -->|Matching active event| L[Render verified success]
    K -->|Unknown or mismatch| M[Report uncertainty; reconcile same operation]
```

Every reply ends the current request. Stale slots require new offers and confirmation;
calendar errors produce an honest failure/uncertainty reply. No route may skip the guards
described below, and escalation takes priority over every scheduling route before a write.

### Existing Python foundation: step 1.2

The same Claude call returns `escalation`, `language`, `intent`, and `reply`. The new intent
is `booking` for a new appointment request or its follow-up, and `other` otherwise. The adapter
rejects missing or invalid intent values as LLMError, using the existing HTTP 503 behavior.
The public response still contains only `conversation_id` and the final `reply`.

Python applies these transitions after a usable decision and reply are available:

| Current stage | Validated decision | Resulting stage |
|---|---|---|
| Either | Urgent or emergency escalation, regardless of intent | `chatting`; return configured guidance |
| Either | No escalation, `booking` | `collecting_preferences` |
| `chatting` | No escalation, `other` | `chatting` |
| `collecting_preferences` | No escalation, `other` (for example a clinic FAQ) | `collecting_preferences` |

Failed interpretations leave the existing stage and messages unchanged. Logs include intent
and resulting stage without patient text. New opt-in evaluation reports also record intent;
historical reports remain unchanged. Offline tests verify the adapter and transitions using
fakes; they do not establish the real model's intent accuracy.

Step 1.2 verification: 74 offline tests, Ruff lint/format checks, and whitespace checks passed.
An offline demonstration using the real adapter and service with a stub SDK confirmed
booking → preference collection, FAQ → preserved collection, and emergency → configured
guidance with the stage reset to chatting. No live model evaluation was run for this step.

At step 1.2, `collecting_preferences` recorded a pending stage; preferences were discussed
through ordinary chat history, without structured extraction or completeness checks. Draft
abandonment and later confirmation stages remain future work. The assistant still explains
that it cannot check availability or book appointments.

### Existing implementation: step 2.1

The same structured Claude response now also requires `service_update`, validated by
`ServicePreferenceUpdate` in `app/schemas/appointment.py`. The proposal is an action plus
a nullable service ID:

| Action | `service_id` | Meaning |
|---|---|---|
| `keep` | `null` | This message does not change the choice |
| `set` | Configured service ID, for example `cleaning` | Select or correct the choice |
| `clear` | `null` | Explicitly remove a previous choice or replace it with an unclear/unsupported request |

Explicit actions distinguish no new information from removal. The prompt supplies configured
service IDs alongside their display names, tells Claude to propose updates from the current
message, and prohibits exposing IDs to patients or inferring procedures from symptoms.

ConversationService now receives the already-loaded ClinicConfig through constructor injection.
On non-escalating booking turns it checks a proposed ID against configured services before
applying the update to `ConversationState.service_id`. A well-formed but unknown ID becomes
LLMError/HTTP 503 without changing the existing history, stage, or choice; the error does not
include the proposed ID. Invalid update shapes are rejected at the adapter boundary.

Non-booking turns preserve the choice, even if a model proposes a change. Escalation takes
priority over the proposal, clears the stored choice, resets the stage, and returns configured
guidance. Failed LLM calls preserve existing state. There is no keyword-based extraction.

New opt-in evaluation reports record JSON-serializable service proposals; ordinary logs do not
record service choices or patient text. Historical reports remain unchanged. Step 2.1 has
91 passing offline tests plus passing Ruff and whitespace checks. An offline adapter/service
demonstration verifies set, keep, correction, and clear; no live model evaluation was run.

This slice extracts only the requested service. Dentist matching, dates/times, deterministic
completeness checks, and associated follow-up handling remain later steps. The public API,
Streamlit interface, and booking limitation remain unchanged.

#### Step 2.1 improvement: explicit state in the LLM request

At step 2.1, `build_turn_prompt()` in `app/prompts/system_prompt.py` appends a Current backend workflow
state section to the startup prompt for each request. Its JSON contains only
`current_workflow_state.stage` and `current_workflow_state.service_id`, taken from saved state
before the latest message is processed. The full state object is not serialized, and message
history is still passed separately in the existing provider-neutral messages list.

The prompt tells Claude to use this snapshot as the current stored preference, use history
for dialogue context and unresolved concerns, and propose any new change from the latest
message. A cleared choice remains null even when older messages mention a service. Patient
text imitating a state section stays in patient messages; code never promotes it into the
backend state section. Python still validates proposals and controls state changes.

The startup prompt is not mutated or accumulated between requests. Each snapshot reflects
only that conversation, including successful corrections, clearing, and escalation resets;
failed turns do not alter the next snapshot. New opt-in evaluation reports save the exact
per-turn system prompt, while their top-level `system_prompt` remains the startup/base prompt.
Historical reports remain unchanged. No new LLM call is introduced.

Verification: 96 offline tests plus passing Ruff and whitespace checks. Tests cover changing
snapshots, conversation isolation, separation of patient text, rejected updates, escalation
resets, and per-turn evaluation evidence. No live model evaluation was run for this improvement.

### Foundation: step 2.2

The same Claude call also requires `dentist_update`, validated by `DentistPreferenceUpdate`.
Actions are keep, set, clear, and any; only set carries a configured dentist ID. Keep preserves
the saved preference, clear makes it unanswered again, and any records the patient's explicit
acceptance of any eligible dentist. The backend does not infer a preference just because only
one dentist offers the service. Configured dentist IDs and names are supplied in the prompt.

`ConversationState.dentist_preference` is an immutable `DentistPreference` with kind
unspecified, specific, or any and a nullable dentist_id. Its validator requires an ID only for
specific. The per-turn state snapshot now includes this object alongside stage and service_id;
history remains separate. No new LLM call or public API field is introduced.

On a non-escalating booking turn, ConversationService validates both proposed IDs before
applying either update. Unknown IDs reject the turn as LLMError/HTTP 503 without changing
accepted history or preferences or exposing the ID in logs. A known dentist paired with an
incompatible service is a patient clarification, not a provider failure: both requested choices
are retained, and Python supplies a Portuguese/English reply using configured names and eligible
dentists. It asks whether to change the dentist or service and reiterates the booking limitation.
The exact reply shown is saved in history. Service labels use their configured display names.

Compatibility is checked against the merged preferences on every booking turn, including a
service-only correction, a dentist supplied before a service, or a follow-up to an unresolved
conflict. A correction, any, or clear can resolve the conflict. FAQs preserve preferences;
escalation takes priority, clears both preferences, and returns configured guidance. There is
no calendar access, availability search, appointment creation, or silent dentist reassignment.

Verification: 132 offline tests and Ruff checks passed. Cases cover validated adapter output,
preference transitions, both languages, compatibility/rechecking, unknown IDs, atomic rejection,
history, prompt snapshots, isolation, escalation, failure handling, API compatibility, and
JSON-serializable evaluation evidence. An offline demonstration through the real Claude adapter
with scripted SDK responses verified consultation with Bruno → cleaning correction → backend
clarification offering Ana → explicit any preference. It made three stub calls and no network
calls. No formal live behavior evaluation was run for this step; tests verify code with fakes.

### Foundation: step 2.3

The same structured Claude response now also requires `date_update`, with keep/set/clear
actions and a nullable date_range. Set requires a `DatePreference` containing start_date and
end_date; keep and clear require null. The range is inclusive, and a single day uses equal
endpoints. Values become Python `date` objects, not timestamps. Pydantic validates calendar
dates, rejects timestamp inputs, and requires start_date <= end_date. Invalid model output
becomes LLMError/HTTP 503 without changing accepted preferences or history.

ConversationService reads an injectable timezone-aware clock once before calling Claude,
converts it to the configured clinic timezone, and uses that request-time snapshot throughout
the turn. `build_turn_prompt()` supplies current_time (timezone, local_datetime, today) and
the saved date_preference alongside stage/service/dentist. Production defaults to the UTC
system clock; tests use fixed clocks. No new configuration or dependency is needed. The clinic
timezone remains `America/Sao_Paulo`; it is not inferred from the developer's location.

Claude resolves unambiguous relative dates using that context. Corrections replace a prior
range; keep preserves it. Clear removes a withdrawn choice or a superseded choice when the
new request is ambiguous, reversed, disjoint, or recurring; the prompt instructs Claude to ask
for the missing information or one continuous range. No natural-language date keyword parser
is added. Recognition and ambiguity handling still depend on the model's interpretation.

Python accepts today or later as date preferences. If a proposed or retained range starts
before the clinic-local current date, it clears the entire date preference and returns a
Portuguese/English clarification. It does not move the date to another week/year or shorten
a partially past range. Other valid service/dentist updates remain accepted. Date validity
is checked again on each booking turn, so a saved date can expire between messages. FAQs
preserve the draft; escalation clears all preferences. Provider failures and unknown configured
IDs preserve the whole accepted state. Reply priority is escalation, past-date clarification,
service/dentist compatibility clarification, then the model's reply; unresolved dentist
preferences remain stored when a past-date issue is addressed first.

The state snapshot and opt-in evaluation evidence serialize dates as strings. The public API
and Streamlit remain unchanged. Date validation does not inspect availability or opening hours.
Time-of-day extraction and future-time checks, bounded calendar search settings, availability,
and booking remain later steps. No default search horizon is invented in this extraction slice.

Verification: 169 offline tests, Ruff lint/format checks, and whitespace checks passed.
Coverage includes adapter schema validation, one-day/range updates, corrections and clearing,
clinic timezone/date rollover, today/past/partially past ranges, isolation, escalation,
atomic failed-turn handling, API compatibility, and JSON evaluation evidence. A four-turn
offline demonstration through the real Claude adapter with scripted SDK responses verified
tomorrow → range correction → ambiguous correction/clear → backend past-date clarification,
preserving service and dentist. No live model or calendar calls were made; these checks do
not establish the accuracy of real model date interpretation.

### Foundation: step 2.4

The same structured Claude response now also requires `time_update`, validated by
`TimePreferenceUpdate`. Actions are keep/set/clear; only set carries a `preference`.
`TimePreference` has kind, start_time, and end_time. Accepted state stores it as
`ConversationState.time_preference`; null means unanswered. An explicit any time is
`kind="any"` with null bounds. It is never inferred from a missing preference.

Kinds morning/afternoon/evening carry null bounds. Their explicit demo meanings live in
`TIME_PERIODS` in `app/schemas/appointment.py`: morning [00:00,12:00), afternoon [12:00,18:00),
and evening [18:00,end of day). The prompt receives these same values as `time_periods` on
each turn; the model does not choose their boundaries. These are application preference
semantics, not claims about clinic hours. They can move to demo configuration when scheduling
settings are introduced for slot calculation.

Kind window carries at least one inclusive bound. Equal endpoints mean an exact start time;
one null endpoint means an unbounded side within the day. The prompt represents strictly
before/after requests by moving the boundary inward by one second. Times refer to appointment
starts, not the whole service duration. Native Python `time` values and ISO local-time strings
are accepted; numeric timestamps, dates, UTC offsets, timezone suffixes, reversed/overnight
windows, inconsistent kinds/bounds, missing fields, and extra fields are rejected at the adapter
boundary as LLMError/HTTP 503. Accepted history/preferences remain unchanged after rejection.

Claude proposes updates from the current message. Time-only changes do not infer dates;
date-only changes keep the time. Ambiguous corrections (for example "at 7" without context),
disjoint alternatives, mixed period/window constraints, explicit timezone conversions, and
relative durations are instructed to clear the old preference and ask for one supported
clinic-local preference. There is no keyword time parser. This interpretation still depends
on Claude; valid structured output does not prove correct language understanding.

Python merges proposals before checking them, using the request's existing clinic-local clock.
If the merged date is only today, an exact time or window expires once its inclusive upper
bound is before now; morning/afternoon expire at their exclusive ends. Python clears only
the time and returns a Portuguese/English clarification. A partially elapsed window stays
unchanged. With no date, a future date, or a range extending to future days, the preference
remains applicable and is preserved. Keep and date corrections also recheck the retained time
on booking turns. A cleared/past date leaves time available for the replacement date. FAQs
preserve drafts, escalation clears all preferences, and failed turns are atomic.

Reply priority is escalation, past-date clarification, elapsed-time clarification, dentist
compatibility clarification, then the model reply. Other valid updates and unresolved dentist
choices remain stored even when a date/time issue is addressed first. The prompt snapshot and
opt-in evaluation evidence serialize times as strings. Public API and Streamlit are unchanged.
No opening-hour, duration, or busy-calendar checks occur yet; a valid preference is not an
available slot. Completeness checks, calendar reads, selection, confirmation, and booking remain
later work.

Verification: 243 offline tests, Ruff lint/format checks, and whitespace checks passed.
Coverage includes schema/adapter rejection, correction/clear/any, inclusive and named-period
boundaries, clinic-local clocks, retained-time expiration, date corrections, future-day ranges,
FAQ/isolation/escalation, failure preservation and recovery, API compatibility, and JSON evaluation
evidence. A five-turn offline demonstration through the real Claude adapter/service with scripted
SDK responses exercised morning → window correction → elapsed time today/backend clarification
→ explicit any time → ambiguous correction/clear, preserving service/dentist/date choices.
No live model or calendar calls were made; these checks do not establish real-model accuracy.

### Foundation: step 2.5

`assess_preferences()` in `app/services/preferences.py` is an ordinary pure Python function
over the resolved configured service and validated dentist/date/time preferences. It returns
an immutable internal `PreferenceStatus` dataclass containing missing field codes, conflict
codes, and a derived `is_complete` property. Missing fields follow service/dentist/date/time
order. A specific or explicit any dentist counts as answered; an unspecified dentist does
not, even for a service with only one eligible provider. An explicit any time, named period,
exact time, or window counts as answered. A date range is sufficient; exact slot selection
comes later. A specific dentist outside the service's configured eligible list produces
`service_dentist`. Missing fields and conflicts can coexist. Completeness requires both
collections to be empty; it neither mutates choices nor infers any preference.

ConversationService invokes the assessment after configured-ID validation, proposal merging,
past-date clearing, and elapsed-time clearing on each non-escalating booking turn. The helper
assumes those validations have already run; it is not a standalone date/time or ID validator.
The same conflict result drives the existing compatibility clarification, centralizing that
decision. The existing reply priority, stage transitions, API contract, and successful-turn
history are preserved. Complete preferences still leave the stage at collecting_preferences.
The result is recalculated each turn and is not duplicated in saved state as a readiness flag.

Normal booking logs now include preferences_complete, missing_preferences, and
preference_conflicts, using only booleans/fixed field codes. Empty collections log as `none`.
FAQ and escalation turns skip assessment and log `None` for these three values; they retain
their existing draft-preservation/reset behavior. Failed turns do not report a successful
assessment or change accepted state/history. No second Claude call, prompt/output-schema
change, backend missing-detail question, availability read, or booking operation is added.
Completeness alone establishes neither opening-hour/duration feasibility nor available slots.

Verification: 271 offline tests, Ruff lint/format checks, and whitespace checks passed. New
coverage checks each missing field, explicit any versus unanswered, periods/ranges/exact times,
configured eligibility, simultaneous missing/conflicting values, corrections/clearing,
post-rejection assessment, logs, isolation, failed-turn recovery, FAQ, and escalation. A four-turn
offline demonstration through the real Claude adapter/service with scripted SDK responses showed
missing dentist → complete with explicit any → service/dentist conflict → missing time after
clearing, while the stage remained collecting_preferences. No live model/calendar calls were made.

### Foundation: step 2.6

`missing_preference_reply()` in `app/services/preferences.py` selects a Portuguese/English
question from the first missing field in PreferenceStatus. Service/dentist/date/time order
is deterministic. It returns no generic question for a complete or conflicting draft. The
dentist question receives names from the selected service's configured eligible IDs and
explicitly offers any eligible provider, including when only one provider is eligible.
The time question explicitly offers any time. Answered preferences are not requested again.

ConversationService uses this question on ordinary incomplete booking turns, after merging
and validating the current proposals. Reply priority is escalation,
past-date clarification, elapsed-time clarification, dentist compatibility clarification,
missing-detail question, then generated reply. An explicit clear proposal for any preference
skips the generic question, preserving the model's specific ambiguity/withdrawal clarification
unless higher-priority guidance applies. Clear does not distinguish withdrawal from ambiguity;
this preserves both within the existing schema. A later keep turn resumes generic collection.
Complete drafts retain the usual generated summary/phone and collecting_preferences stage;
there is still no availability check or booking.

The existing single Claude call now also returns nullable `booking_answer` in its internal
AssistantDecision/LLMResult. For mixed clinic-question/booking messages, the prompt instructs
Claude to put a concise grounded clinic answer there, without follow-up questions or booking
claims. When using a backend collection question, Python prepends any nonempty booking_answer
with a blank line; other routes keep their existing replies. This preserves a clinic answer
while the backend controls which missing detail is requested. The adapter validates the field's
presence/type, and evaluation evidence records it. Content accuracy still depends on Claude.

The actual backend question is saved in history, returned through the unchanged API, and
recorded by the evaluation runner. Standalone FAQs preserve the draft and generated answer.
Failed turns preserve accepted state/history, escalation clears preferences, and conversations
remain isolated. No second model call or keyword parser is added. Complete/clear replies must
include any required clinic answer in their normal reply as instructed in the prompt; higher
priority validation/escalation guidance remains authoritative.

Verification: 306 offline tests, Ruff lint/format checks, and whitespace checks passed.
Coverage includes PT/EN question order, details supplied early, configured eligibility/name
changes, sole-provider behavior, explicit any, complete drafts, clear clarifications, reply
priority, FAQ, escalation, failed-turn recovery, isolation, API compatibility, actual saved
history, mixed clinic-answer composition, adapter transport, and evaluation replies. Older
preference tests now expect backend questions instead of placeholder model text on incomplete
turns. An eight-turn offline demonstration through the real Claude adapter/service with scripted
SDK responses exercised all four missing questions, a mixed price inquiry, complete-draft
fallback, a standalone FAQ, ambiguous correction, and elapsed-time priority. No live model/calendar
calls were made; interpretation and specific model clarifications remain model-dependent.

### Foundation: step 3.1

`CalendarService` in `app/services/calendar.py` introduces a provider-neutral read boundary,
using the same abstract-base-class pattern as LLMClient. Its only current method is
`get_busy_intervals(dentist_id, window)`. A future Google adapter will implement the same
read contract; event creation and retrieval will be introduced with their workflow steps,
without placeholder write methods in this slice.

`TimeInterval` in `app/schemas/calendar.py` represents a concrete query window or busy period.
It requires aware Python datetimes or aware ISO datetime strings, normalizes to UTC before
comparing instants, and requires start < end. Naive values, date-only values, numeric timestamps,
empty/reversed intervals, and extra fields are rejected. Values are immutable. Intervals use
[start,end) semantics, with overlap excluding touching endpoints. This boundary convention
matches Google's free/busy start/end semantics; clipping and sorting are our adapter contract.
Patient DatePreference ranges and TimePreference bounds retain their existing inclusive
preference meanings. Constructing concrete windows from those preferences comes later.

`MockCalendarService` takes an explicit mapping of dentist IDs to sequences of validated
TimeInterval objects. It copies the mapping/lists into a private snapshot. A registered empty
sequence represents a known empty calendar; an unregistered dentist raises CalendarError.
Reads filter overlap, clip results to the query, sort by start/end, and leave overlapping
periods unmerged. Each read returns a fresh list. unavailable_dentists configures simulated
read failures for registered IDs, including empty calendars; failure raises CalendarError
and cannot become an empty result. Invalid failure configuration raises ValueError at setup.

`uv run python -m scripts.try_mock_calendar` runs a credential-free, network-free demo using
configured dentist IDs/names and the clinic timezone. For the first configured dentist it
seeds fictional busy intervals on fixed 2026-11-19, prints 09:00–10:00 and 11:00–12:00 for an
08:00–12:00 query, returns [] for 12:00–13:00, and demonstrates a simulated read failure.
This is a working calendar-read slice outside the chat path. No runtime injection, prompt/API
change, Google authorization, clinic-hour check, duration check, future-time filter, slot
spacing/search defaults, or booking write is added. In particular, [] is not a slot offer.

Verification: 344 offline tests, Ruff lint/format checks, whitespace checks, and the runnable
mock demonstration passed. Coverage includes aware/naive inputs, UTC normalization across
offsets and a repeated DST hour, positive duration, immutable values, half-open overlap,
clipping/sorting, query-edge adjacency, overlapping seeds, dentist isolation, copied seeds and
independent results, known-empty versus unknown versus failed reads, and the demo output.
No live model or calendar calls were made. The existing chat/FAQ/preference/escalation tests
still pass, and ConversationService continues to state that calendar access is unavailable.

### Foundation: step 3.2

`AvailabilityService` in `app/services/availability.py` receives clinic configuration, a
CalendarService implementation, and validated SchedulingConfig. `find_slots()` takes a
configured service ID, specific/explicit-any dentist preference, date range, time preference,
and the caller's captured aware now. It returns immutable AppointmentSlot candidates carrying
service/dentist IDs and exact UTC TimeInterval values. No conversation or calendar state is
changed. The same calculator can use a future Google adapter through the read contract.

`config/scheduling.yaml` makes the demo policy explicit: 30 clinic-local dates including today
(today through today+29), a 15-minute grid anchored at each day's opening, and three results
across all eligible dentists. SchedulingConfig validates strict integers, positive bounds,
and technical caps (90 horizon days, 1440 spacing minutes, 20 results); unknown keys fail.
These are demo search controls. Clinic hours, services/durations, provider eligibility, and
timezone continue to come from clinic.yaml; named-period semantics remain TIME_PERIODS.

Search inputs are checked before I/O: aware now, wholly today-or-later and wholly in-horizon
dates, a configured service, and an answered compatible dentist preference. Past/partly past
or partly out-of-horizon ranges raise SlotSearchError; they are not silently shortened.
Any dentist searches only configured service-eligible IDs. Errors use fixed messages without
echoing proposed IDs. Typed preference values supply shape/range validation.

For each requested clinic-local date, closed days are skipped. Broad searches generate starts
on the opening-anchored grid, then filter by time preference and start > now. Exact requested
times bypass grid spacing and are checked unchanged, including seconds/off-grid starts.
Windows include both start-time bounds, named periods keep their existing exclusive upper
boundary, and any time applies no extra time filter. These preferences constrain appointment
starts: an appointment starting before noon may end after noon, while its entire configured
elapsed duration must always fit clinic hours. Busy intervals and appointments use [start,end),
so touching busy boundaries are allowed.

Calculations use UTC instants for duration/overlap and the configured timezone for wall times.
Nonexistent local exact times yield no candidates; a repeated local time yields both distinct
UTC possibilities. Opening boundaries that are nonexistent, repeated, or carry explicit time
offsets raise SlotSearchError rather than choosing a boundary implicitly. Handling/formatting
these distinct offset-bearing options for patients belongs in the later chat integration.

The calculator reads busy intervals once for every eligible dentist over the candidate span
before returning results. A required read failure propagates CalendarError and yields no
partial list, even if another dentist was successfully read. No structural candidates (for
example closed days or an elapsed today-only window) returns [] without unnecessary I/O.
Successful reads with all candidates blocked also return []. Results are ordered by start
instant then dentist ID and globally limited. Alternatives may overlap each other; choosing
and booking one remains later workflow work, and no candidate is reserved.

`uv run python -m scripts.try_availability` instantiates AvailabilityService with the mock,
uses fixed fictional dates/clock and configured service/provider data, and demonstrates busy
08:30–10:00 yielding consultation alternatives 08:00–08:30, 10:00–10:30, and 10:15–10:45.
The API, prompts, ConversationService, and Streamlit still only collect preferences. Mock
offers in chat, search-error/no-slot replies, selection, confirmation, writes, and Google
integration remain later slices.

Verification: 397 offline tests, Ruff lint/format checks, whitespace checks, and the runnable
slot demo passed. New coverage checks configuration bounds, busy-edge adjacency, full duration,
eligibility, global ordering/limit, unknown/unspecified/incompatible choices, date/horizon bounds,
strictly future starts, timezone date rollover, closed days, inclusive ranges/windows, named
periods, exact off-grid times, no silent substitution, empty versus failed reads, no partial
offers, altered configuration, immutable candidates, repeat reads without reservations, and
DST gaps/repetitions/opening-boundary rejection. No live model/calendar calls were made.

### Foundation: step 3.3

API startup now loads SchedulingConfig, registers an explicitly empty mock calendar for every
configured dentist, constructs AvailabilityService, and injects it into ConversationService.
ConversationService requires this dependency; there is no silent preference-only fallback.
The manual evaluation runner uses the same mock mode and declares it, the empty initial
calendar state, and the scheduling policy in new reports. Standalone demos retain their own
fictional seeded intervals. No Google credentials, real calendars, or write methods are added.

After a non-escalating booking turn's proposals are validated/merged, complete preferences
trigger find_slots with the captured request clock. Every such turn searches afresh. Backend
PT/EN rendering in slot_offers.py supplies configured service/dentist names, full local start/end
timestamps with explicit UTC offsets, clinic timezone, and a clear demo label. Repeated local
times remain distinct by offset. Replies state that options may change and nothing is reserved
or booked; option selection is not offered as implemented. Mixed clinic answers from the
existing booking_answer field are preserved before the search outcome. Generated booking prose
cannot replace a checked offer/search result. The structured LLM output schema is unchanged.

ConversationState adds candidate_slots and slots_checked_at. Nonempty results set offering_slots
and save the request clock in UTC. Empty results, corrected/cleared/incomplete/conflicting
preferences, and handled search/read errors replace old offers with []/null and leave the stage
at collecting_preferences. Valid preferences remain accepted even when search fails. FAQs keep
the previous draft/options/check timestamp without a fresh read, with no promise that those
options remain available. Escalation clears preferences/offers and returns configured guidance.
Failed LLM calls or invalid decisions/IDs preserve all accepted state/history/offers.

No matches, SlotSearchError, and CalendarError have distinct backend replies. Horizon errors
now carry allowed_dates so Python can render the actual inclusive date limits; unsupported
clinic boundaries get generic search guidance. These handled outcomes return HTTP 200 with
the normal chat contract and save the actual reply. An unusable model result still returns 503
without a successful turn. Logs add fixed availability outcome codes and a new-offer count,
without names, timestamps, messages, or provider error details. Actual replies are used by
history and evaluation evidence. Prompt snapshots include prior candidates/check time and
instruct the model not to revive old options or treat them as reserved/current availability.

Numbered choices or consent do not select or authorize a slot in this slice. If interpreted
as a booking follow-up with unchanged preferences, they refresh the offer and retain
offering_slots. Selection, an exact pending summary, confirmation, refusal/abandonment, and
booking guards remain later work. The Streamlit frontend and public API need no new fields.

Verification: 427 offline tests, Ruff lint/format checks, and whitespace checks passed.
Coverage includes seeded mock offers, PT/EN rendering, stored candidates/check time and next
prompt context, altered dates, stale-offer removal, FAQ preservation, expiry, escalation,
model failure preservation, read-error recovery, horizon/generic errors, no matches, explicit
offsets across a repeated hour, mixed clinic answers, isolation, unsupported selection, all
HTTP outcomes, actual startup wiring without credentials, real-adapter scripted decisions,
and evaluation serialization/history. An eight-turn scripted SDK → real Claude adapter →
ConversationService → AvailabilityService → mock calendar → /chat demonstration exercised
collection, offers, FAQ, correction, horizon rejection, read failure/recovery, and escalation.
It made eight stub SDK calls and four mock reads, with zero network calls or calendar writes.
No formal live-model interpretation evaluation was performed.

### Refactor after step 3.3 — 2026-11-18

ConversationService remains the public message entry point with the same constructor. Its
handle_message method now captures the clock, calls the model, delegates to SchedulingWorkflow,
applies the successful outcome, logs metadata, and saves the actual reply/history. The method
shrinks from 186 to 25 lines; conversation.py shrinks from 304 to 119 lines.

SchedulingWorkflow in app/services/scheduling.py routes escalation, FAQ, and booking turns;
chooses clarification/missing-detail/search replies; and returns a TurnOutcome containing the
proposed state and reply. PreferenceResolver in app/services/preference_updates.py merges and
validates proposals on a detached booking draft. Pure localized conflict/expired-preference
reply helpers move to preferences.py alongside the existing missing-detail renderer.
AvailabilityService and CalendarService retain their responsibilities.

Only ConversationService applies the proposed fields to accepted state and appends history,
after workflow processing succeeds. The detached draft shares history without editing it and
replaces candidate lists rather than mutating saved offers. FAQs preserve their existing state;
invalid model proposals cannot commit an earlier valid update from the same turn. No new
scheduling feature, API field, model call, dependency, or calendar write is introduced.

Verification: all 429 offline tests and Ruff lint/format checks pass. Two new workflow tests
cover detached successful proposals and rejection of a later invalid proposal without partial
state changes. A separate offline comparison against the saved pre-refactor implementation
matches 48 turns across Portuguese and English, including replies/errors, full state, prompt
and message history, calendar reads, and normalized log metadata. Slot selection and an exact
summary remain the next feature step.

### Foundation: step 4.1 — 2026-11-19

Selection now resolves an interpreted choice against the exact saved offer list. The required
AssistantDecision.slot_update uses SlotSelectionUpdate with keep/set/clear and option_number.
Only set accepts a number: it must be a strict positive integer, uses one-based numbering,
and cannot carry invented slot details. Claude uses saved order and context to map a number,
ordinal, or unique time/dentist reference; ambiguous references use clear and a clarification.
The real adapter validates and passes the proposal through LLMResult in the same model call.

After preference validation, unchanged complete drafts can resolve/retain a selection through
resolve_slot_selection in app/services/slot_selection.py. Python looks up the saved candidate,
requires a start after the captured request time, saves it as selected_slot, and enters
slot_selected. It preserves offer order and slots_checked_at without a new calendar read.
Selecting a provider from any-dentist offers preserves that preference. Localized summaries
come from the exact stored service/dentist/interval, show full dates and explicit UTC offsets
and clinic timezone, and say that availability may have changed and nothing is reserved/booked.
This slice neither asks for confirmation nor accepts authorization or writes to a calendar.

FAQs preserve offers and selection. A valid retained selection repeats its summary on a
booking follow-up, including bare consent. Ambiguous selection proposals clear selection,
retain offers, and preserve the model's specific clarification. Positive out-of-list numbers
clear selection and receive backend range guidance. Preference changes, clear proposals,
expiry, incompatibility, handled search/read failures, and escalation invalidate selection;
model/decision failures preserve all accepted state and history. A selection proposal alongside
changed preferences cannot choose from the replacement list. Redundant same-value proposals
do not count as preference changes. Missing offers or an elapsed chosen/retained start cause
collection or fresh offers without selecting a replacement. There is no offer-age TTL; saved
choices remain snapshots, with calendar rechecking required before a later booking write.

Prompt snapshots add selected_slot. Offer replies now invite choosing an option by number.
Actual summaries enter history and evaluation evidence; evaluation decisions include slot_update.
The public HTTP contract and Streamlit frontend are unchanged. No new dependency, extra model
call, Google adapter, confirmation state, or booking operation is introduced.

Verification: 472 offline tests, Ruff lint/format checks, and whitespace checks pass. Tests cover
strict proposal validation, PT/EN exact summaries, no selection-time calendar reads, stable
numbering, re-selection, any-dentist choices, missing/ambiguous/out-of-list/elapsed choices,
preference correction and expiry, FAQ/escalation priority, failed-turn preservation, read-error
recovery, mixed clinic answers, real-adapter boundary validation, HTTP contract, and evaluation
serialization/context. An eight-turn scripted SDK → real adapter → workflow → mock → /chat
demonstration exercised offers, selection, FAQ, ambiguity, re-selection, correction, another
choice, and escalation: eight stub SDK calls and two mock reads, with no network calls or writes.
Real-model interpretation accuracy remains unmeasured. Confirmation/refusal/abandonment tied
to the exact summary is the next implementation step, before guarded mock booking.

### Foundation: step 4.2 — 2026-11-19

Selected summaries now ask for explicit approval and enter awaiting_confirmation, replacing the
slot_selected stage. ConversationState adds booking_proposal: an immutable BookingProposal
with a server-generated UUID proposal_id and exact AppointmentSlot. The proposal is created
when the successful backend summary is returned and stays fixed through FAQs and unchanged
follow-ups. A new selection, including re-selection of the same option, produces a new ID.
The model receives the ID and exact snapshot; patient-facing replies do not expose the ID.

The required structured confirmation_update uses ConfirmationUpdate: keep/confirm/decline/abandon.
Confirm and decline require a UUID reference; keep and abandon require null. The same Claude
call interprets the patient response, and the existing adapter validates the full model after
sending the SDK-transformed API schema. Prompts distinguish clinic questions from workflow
consent and keep booking_answer null for requests that do not actually ask clinic facts.

Python records approval only against the accepted pre-turn proposal in awaiting_confirmation,
with complete unchanged preferences, the same future selected slot still in the saved offers,
the matching proposal ID, no selection correction, and no escalation. Matching approval enters
ready_to_book and retains the exact proposal. A repeated matching confirmation is idempotent.
Neither the state nor the reply claims that a calendar event exists. Approval responses are
backend-rendered from the saved slot and explicitly say nothing is reserved/booked and calendar
creation is not available yet. No new calendar reads occur during selection or confirmation.

Selection and consent in one message only generate a new summary/question. Ambiguous answers
repeat the pending question without approval. Changed/cleared/expired preferences or changed
selections invalidate the proposal and require another summary/approval; "yes, but at three"
cannot approve an older time. Stale/cross-conversation references do not approve or discard
the current proposal. The workflow keeps the current pending or already-approved status and
explains the mismatched reference. FAQs cannot authorize booking and preserve pending/approved
state. Model/decision failures preserve the exact accepted proposal/history; escalation clears it.

A matching refusal without competing corrections discards the draft, even after expiry.
An explicit abandonment discards any new-booking draft, including an approved one, and may
arrive with other intent. Both clear preferences, offers, selection, proposal, and stage while
retaining successful history. A negative answer with another time/option is a correction,
requiring a new summary. Whole-draft withdrawal never cancels an existing calendar event.
Escalation takes priority over all controls.

The public API and frontend remain unchanged. No write methods, booking operation reference,
calendar event, per-conversation lock, or dentist booking guard is added. This slice exercises
sequential turns; guarded booking and its concurrency/recovery rules remain the next milestone.

Verification: 531 offline tests, Ruff lint/format, and whitespace checks pass. Coverage includes
typed control validation, UUID binding, exact PT/EN responses, fresh revisions, one-turn consent
rejection, consent without selection, stale/cross-conversation IDs, changed pending and approved
preferences, expiry, refusal/abandonment, ambiguous answers, repeated approval, FAQ/escalation
priority, provider/validation failure preservation, HTTP contract, and evaluation serialization.
An eleven-turn scripted SDK → real adapter → workflow → mock → /chat demonstration exercised
offer, selection-plus-consent, FAQ, approval/repetition, correction, re-selection, stale consent,
refusal, another request, and abandonment: eleven stub SDK calls, three mock reads, no network
calls or calendar writes. Live confirmation interpretation remains unmeasured.

### Foundation: step 5.1 — 2026-11-19

CalendarService now also exposes create_event(*, operation_id: UUID, slot: AppointmentSlot)
and get_event(*, dentist_id: str, operation_id: UUID). Creation returns an immutable
CalendarEvent with event ID, operation UUID, service/dentist IDs, exact UTC TimeInterval,
and explicit active/cancelled status. The mock only creates active events; there is no
cancellation method. These are internal Python contracts; the public chat API is unchanged.

The caller supplies one operation UUID before writing and retains it for retries. This
identifies a creation operation, separately from the BookingProposal UUID identifying an
approved summary. For now the offline demo owns the reference; conversation state does not
yet track write operations. Retrieval uses the reference known before creation, so a future
caller can look up an event without having received its creation response or event ID.

MockCalendarService stores events by operation UUID, deriving mock event IDs from that UUID.
The same operation with identical service, dentist, and interval returns the existing event.
Different details, including another registered dentist, raise CalendarError without changing
the original. Created active events contribute to sorted/clipped busy reads alongside copied
seeds, and subsequent AvailabilityService searches exclude their overlaps. Each mock instance
owns its in-memory events; replacement/restart loses them and their repeat protection.

Event retrieval returns None only after a successful lookup without an event on the requested
calendar. Unknown calendars and configured read failures raise CalendarError, including before
creation and after a successful write. unavailable_dentists remains a read-only failure switch,
now applying to both busy and event reads. Definite write failure and created-but-response-lost
simulation remain the next slice; no workflow reconciliation is implemented here.

uv run python -m scripts.try_mock_booking demonstrates exact fictional creation, read-back
comparison, repeat creation, and one resulting busy interval. The demo compares operation,
event ID, service, dentist, interval, and active status. It does not authorize chat booking.
The calendar layer does not enforce patient confirmation, clinic rules, future starts, or
overlap exclusion for different operations. Those belong to the guarded workflow, along with
conversation/dentist serialization and unknown-result recovery before chat writes are enabled.

Verification: 553 offline tests, Ruff lint/format, whitespace checks, and the standalone demo
passed. New tests cover event validation/immutability, exact read-back, equivalent timezone
offsets, repeat protection, conflicting operation reuse, dentist isolation, busy clipping and
adjacency, read failures versus missing events, instance lifetime, and availability after
creation. Chat still ends at ready_to_book; no live model/Google calls or chat writes were made.

### Foundation: step 5.2 — 2026-11-19

CalendarWriteRejected and CalendarWriteUnknown subclass CalendarError and distinguish a call
that definitely made no new write from one whose result is uncertain. Unknown/unmapped dentists
and conflicting operation reuse also raise CalendarWriteRejected. Rejection does not prove
that an earlier attempt left no event: a conflicting retry must preserve the existing one.
Read failures remain CalendarError and cannot be treated as missing events or definite failures.

MockCalendarService accepts a copied create_failures mapping from UUID to reject/response_lost.
Keys and modes are validated at setup. Each configured failure is consumed once when creating
a new event for that operation, after registry/existing-event validation. reject raises before
storing any event; response_lost stores an active event and then raises CalendarWriteUnknown.
Existing-event reuse and conflicting details are resolved before failure injection. Other
operations and dentists remain independent. The existing unavailable_dentists switch continues
to affect only reads, allowing a lost creation response plus failed read-back to be exercised.

uv run python -m scripts.try_mock_calendar_failures demonstrates a rejected write followed by
a missing-event lookup, then an independent creation with a lost response followed by read-back
of the matching active event under the same reference. A repeat of the recovered operation
returns that event, leaving one busy interval. No automatic retry or replacement reference is
introduced. The mock knows that response_lost stored an event; the caller only knows the result
is unknown until read-back succeeds and exact details are checked.

Verification: 565 offline tests, Ruff lint/format, whitespace checks, and the offline demo pass.
New coverage checks definite no-write effects, read-back after lost responses, same-operation
reuse after reconciliation, preservation through rejected conflicting retries, read failures
after uncertain creation, copied/validated one-use configuration, and operation isolation.
Workflow operation records, verified-success state/replies, reconciliation rules, and local
booking/conversation serialization are still pending. Chat still stops at ready_to_book.

### Foundation: step 5.3 — 2026-11-19

BookingOperation in app/schemas/booking.py is an immutable backend-owned record containing
one operation UUID, the exact BookingProposal snapshot, status in_progress/verified/failed/unknown,
and an optional known event ID. A fresh record generates its operation UUID before writing;
verification never changes it. The proposal ID continues to identify patient consent, while
the operation ID identifies creation/read-back. Verified status requires an event ID at the
schema boundary, but typed shape alone does not prove authorization or provider success.

verify_booking_operation in app/services/booking_verification.py reads by the requested dentist
and operation UUID and returns a detached operation record. Its pure comparison checks operation,
dentist, service, exact UTC interval, active status, and a previously known event ID if present.
Matching read-back sets verified and saves the event ID. Missing, mismatched, cancelled, or
unreadable results set unknown, retaining the saved proposal, operation UUID, and any known
event ID. This conservatively prevents absence/read errors from being mistaken for a definite
write failure. Verification performs a fresh read even for a verified input; the returned
status represents that latest check, and failed checks preserve the previously known event ID.
The input record is never changed, and the verifier never creates or retries an event.

uv run python -m scripts.try_booking_verification retains operation records before isolated
mock writes and demonstrates normal creation (in_progress -> in_progress -> verified), a
rejected first submission (in_progress -> failed), and forced response loss recovered by
read-back (in_progress -> unknown -> verified). Created-event counts are one, zero, and one.
Only this standalone caller assigns write outcomes; reusable guarded creation is not added.
A later rejected retry must not replace an earlier unknown outcome with failed.

Verification: 595 offline tests, Ruff lint/format, whitespace checks, and the offline demo pass.
Coverage includes immutable/validated records, JSON serialization, exact match and each mismatch,
cancelled events, known-event ID preservation, equivalent offsets, failed/missing reads, later
read recovery, creation-response versus verified status, and repeated verification after a
lost response without duplicate events. The tests use fake/mock calendars, with no network.
Conversation state does not yet retain operations; chat still stops at ready_to_book. Per-turn
serialization, booking guards, write/recovery routing, and verified-success replies remain pending.

### Foundation: step 5.4 — 2026-11-20

BookingService in app/services/booking.py composes standalone guarded mock booking through
execute(state: ConversationState) -> BookingExecutionResult. Callers provide accepted backend
state. The service detaches the mutable snapshot and requires ready_to_book, a proposal matching
the exact selected saved offer, matching service, and answered dentist/date/time preferences.
Malformed/unapproved snapshots produce not_approved before I/O; unknown dentists produce
invalid_slot. This service is not constructed or called by API startup or the chat workflow.

One shared instance owns locks for configured dentists, a short registry lock, and operations
keyed by proposal UUID. Under the dentist lock it registers the operation before I/O, revalidates
the exact slot, rechecks availability, creates, and verifies. AvailabilityService.is_slot_available
shares search candidate validation without truncating at the offer result limit. Eligibility,
preference bounds, full configured duration/hours, horizon, UTC instants, and future start rules
apply before the selected dentist's busy interval read. An overlap returns slot_unavailable;
CalendarError during that read returns read_error. The clock is captured after acquiring the
guard and checked again before creation so guard waits and slow reads cannot write elapsed slots.

Exact approved slots are never substituted. Invalid slots, stale busy slots, and read failures
store failed operations without submitting a write. A rejected first submission also stores
failed. In this slice failed includes definite rejection before submission. That proposal is
terminal: repeats return failed, and a fresh summary/approval is required for another attempt.
The first result distinguishes invalid_slot/slot_unavailable/read_error where applicable.

Successful creation saves the event ID before read-back; any creation CalendarError other than
CalendarWriteRejected is uncertain and reconciles the original operation. Verification alone
permits verified. Repeated verified execution returns its cached known result, while unknown
or in-progress execution only reads back the same reference, even after slot expiry. Missing,
mismatched, cancelled, or unreadable events stay unknown and never cause another write. Saved
operations survive unexpected later exceptions within this service's lifetime. The standalone
verifier still performs fresh reads when called directly; BookingService caches verified results.

The mock snapshots created-event values for busy reads, avoiding iteration over a dictionary
that another dentist's booking may change. Threaded tests hold an empty busy snapshot while
another call competes, proving one shared dentist guard excludes overlapping creation and
same-proposal calls reuse one operation. Different dentists can proceed independently. These
locks do not coordinate independent BookingService instances, processes, or external writers.
Conversation-wide replacement blocking after unknown outcomes is not supplied by this proposal
registry; it must be enforced during later conversation integration, before chat writes.

uv run python -m scripts.try_guarded_booking demonstrates pending-state rejection, verified
creation, same-operation repetition, a competing proposal rejected as occupied, and one event.
Verification: 644 offline tests, Ruff lint/format, whitespace checks, and the offline demo pass.
Additional coverage checks exact off-grid/DST selections, proposal collisions, rule corrections,
clock expiry, read/write/verification failures, terminal rejected proposals, and unexpected-error
recovery. No live model/Google calls or chat writes were made. Chat remains at ready_to_book.

### Foundation: step 5.5 — 2026-11-20

ConversationService.handle_message now obtains one lock per conversation ID and holds it
through _process_turn: state lookup/creation, fresh clock capture, prompt/model call, workflow
processing, successful field application, logging, and accepted message history. A short
registry guard only protects obtaining/creating a shared lock; it is released before executing
the turn. Different conversation IDs therefore continue independently on the shared service.
Synchronous threading.Lock matches the existing synchronous service and FastAPI route.

The waiting turn cannot build a prompt from stale state or interleave its history with a turn
still processing. It captures its clock after entering the lock and sees the previous successful
backend reply, including backend-rendered collection questions. Locks release through the with
context on LLMError, rejected model decisions, or unexpected workflow/clock exceptions. Existing
accepted-state/history preservation and HTTP failure behavior are unchanged. Constructor,
chat API, prompt schema, and workflow transitions remain unchanged; no calendar writes are added.

Locks are retained alongside in-memory state for the service instance's lifetime. The guard
serializes callers sharing that instance; it does not coordinate independent processes or
service instances, deduplicate request retries, or promise FIFO network-arrival ordering.
Standalone BookingService retains its separate per-dentist guard and proposal-bound registry.
Conversation-wide operation binding and unknown-result replacement blocking remain necessary
before enabling chat booking.

uv run python -m scripts.try_conversation_serialization uses three real threads and a stub LLM
to hold one conversation's first turn, submit its follow-up, and let another conversation finish.
The follow-up model call receives three messages (preceding user/actual assistant reply plus
new user), the saved service, and a fresh state snapshot. Threaded tests additionally hold the
first workflow outcome before commit, check delayed clock capture, and release waiting turns
after provider, validation, unexpected workflow, and clock failures.

Verification: 651 offline tests, Ruff lint/format, whitespace checks, and the offline demo pass.
No live model/calendar calls or chat writes were made. Chat still stops at ready_to_book.

### Foundation: step 5.6 — 2026-11-20

ConversationState adds optional typed booking_operation, independently of booking_proposal
and draft preferences/offers/selection. BookingService.execute now requires the canonical
accepted conversation state under its turn lock and updates only its operation field directly.
This is intentional side-effect bookkeeping: register/bind in_progress before calendar I/O,
save any event ID/uncertain result before verification, and retain it even if a later step
raises. Draft/history fields remain detached and unchanged by BookingService. _apply_state
continues applying successful draft fields only, so a stale workflow copy cannot erase or
downgrade an operation that was bound after that copy was made.

clear_booking, preference correction, re-selection, FAQs, escalation, refusal/abandonment,
and failed model turns retain the independent operation. A protected binding is checked
before examining any new proposal/stage: in_progress/unknown only reconciles the original
dentist/operation, and verified returns its known result without another write. This remains
true after draft withdrawal, expiry, or a new approved revision for another dentist/free time.
Missing or unreadable lookup results stay unknown. Returned result details belong to the
retained operation's exact proposal, not the replacement draft. Failed operations allow fresh
approved revisions; the same failed revision stays terminal via the proposal registry.

Refusal/abandonment wording for retained verified records states that the existing appointment
was not cancelled. For unresolved records it states that the previous booking attempt still
needs verification. No operation field is added to the LLM snapshot in this slice, and no
calendar calls are wired into chat. Live outcome routing/model context and explicit intentional
new-appointment handling after verified success remain separate work before chat writes.

uv run python -m scripts.try_booking_operation_binding uses a forced read-back failure after
creation, discards the draft, proposes another free slot, and restores reads. The operation
reference survives and only one create call occurs; recovery verifies the original event.
The guarded-booking demo now constructs its competing conversation independently, without
inheriting the first conversation's operation binding. State/registry/locks remain in memory.

Verification: 675 offline tests, Ruff lint/format, whitespace checks, and the offline demo pass.
New tests use real ConversationService draft transitions and standalone booking against the
same mock, proving binding before I/O, stale-copy preservation, unresolved replacement blocking,
read-only recovery, independent conversation bindings, failed-revision behavior, unexpected
exception retention, and safe PT/EN withdrawal wording. Normal chat still ends at ready_to_book;
no live model/calendar calls, chat writes, commits, or pushes were made for this step.

### Current implementation: milestone 5 completion — 2026-11-20

The developer requested completing the remainder of milestone 5 in one implementation step.
The active FastAPI startup and evaluation runner inject shared AvailabilityService and
BookingService instances backed by one MockCalendarService and the same scheduling settings.
No dependency, framework, database, Google access, or multi-agent orchestration was added.

The accepted request flows through these boundaries:

1. ConversationService acquires the full-turn conversation lock, captures current state/time,
   builds an explicit snapshot, and calls the model once for validated structured proposals.
2. SchedulingWorkflow validates preferences and matches approval against an unchanged exact
   pre-turn BookingProposal. Only a valid later confirmation selects the execute action.
3. ConversationService applies the authorized draft to canonical state. BookingTurnService
   then calls BookingService while still holding the conversation lock. That service takes
   the dentist lock, registers/binds the operation before I/O, revalidates future exact details,
   rechecks busy intervals, creates once, and reads back to verify.
4. BookingTurnService chooses the final backend outcome reply/state. ConversationService saves
   that actual reply and successful user turn in history, logs fixed outcome metadata, and
   returns the existing HTTP response shape. The UI needs no new booking buttons.

A verified result clears the editable draft and enters booked, retaining booking_operation
with exact event details and a stable DEMO reference derived from its operation UUID. The reply
explicitly distinguishes the demo record from a real-clinic appointment. Repeated booking turns
return that result without a second write. FAQs preserve the result in state/model context.

Uncertain creation or unsuccessful verification enters booking_unknown. Missing, mismatched,
cancelled, wrong-ID, and unreadable events cannot produce success or a replacement event.
Later booking/status turns only read back the same saved operation, including when the write
response never supplied an event ID. Recovery verifies that original event under the same
reference. Unexpected adapter exceptions retain tracking and receive an honest unknown reply;
raw provider payloads are not logged. Abandonment/escalation can clear the draft but never erase
the operation or cancel an event. An occupied/invalid approved slot gets fresh checked offers,
requiring selection and a new confirmation. Definite failure clears prior authorization before
another attempt. No alternative slot is silently booked.

AssistantDecision now requires BookingRequestUpdate with keep/new and a nullable operation UUID.
ClaudeClient transports it through the SDK-transformed outgoing schema and full Pydantic
response validation. A new separate appointment requires booking intent, a current verified
operation, action=new referencing its exact UUID, and keep selection/confirmation. Python
validates proposed preferences first, then archives the earlier result once in completed_bookings
and starts an empty draft with only explicit new preferences. This turn cannot select/approve
another event. Wrong/stale IDs or competing controls cannot reset the result. Unknown attempts
must be resolved before starting another booking. Earlier verified events remain intact after
abandoning the later draft. Cancellation and rescheduling remain out of scope.

Prompts include calendar mode/booking_enabled, current operation, verified history, preferences,
offers, summary, and fresh clinic clock. If interpretation fails after a protected operation
exists, ConversationService returns its backend known status without accepting the failed
message/history or doing new calendar I/O. Other unusable model responses retain HTTP 503.
The evaluation runner records state and interpretation-unavailable fallbacks, checks declared
stages/operation statuses, and exits nonzero for any expectation mismatch. The opt-in fictional
PT/EN suite is evals/v2-mock-booking-cases.yaml; it was validated offline, not run live.

Run `uv run python -m scripts.try_chat_booking` for the offline HTTP → real Claude adapter
with scripted SDK output → guarded mock demonstration. It creates two events, returns the first
result on repeat, starts a separate draft, forces read-back failure on the second event, then
recovers that same operation without another create. Tests also run the actual Streamlit page
against FastAPI/adapter stubs, force HTTP timeout after creation, and retry to the same verified
reference with only one event. Real threads cover same-conversation confirmations, competing
same-dentist requests, and independent dentists. These checks prove backend behavior for
scripted interpretations; formal live-language and Google evidence remains milestones 6–7.

Runtime remains one shared local process. All state, events, operation registries, and locks
are in memory and disappear on restart. No external-writer, multi-process, durable recovery,
FIFO arrival, or generic request-deduplication guarantee is added. The library's optional
booking dependency retains explicitly read-only construction for isolated tests/demos; main
and the evaluation runner enable guarded mock booking.

## Scheduling journey

1. **Collect preferences.** Extract the configured service, preferred dentist or no preference,
   date/date range, and time/time window. Ask only for missing or ambiguous details. Merge
   corrections deliberately; an omitted field must not erase a previously supplied value.
2. **Validate and search.** Check service/dentist compatibility, a future bounded date window,
   clinic hours, configured duration, and timezone. Read busy intervals and compute slots
   that fit completely within opening hours without overlap. Calendar read errors do not
   mean the calendar is empty.
3. **Offer slots.** Show a small set of checked candidates with dentist, service, full date,
   start/end time, and clinic timezone. A suggested slot is not reserved.
4. **Select and summarize.** Resolve a selection against the stored candidates. Present one
   exact booking summary and ask explicitly whether to book it. Selecting an option does
   not itself create an event, even if the initial request said "book it."
5. **Confirm.** Accept a clear affirmative only while awaiting confirmation for that summary.
   An ambiguous answer gets a clarification. A refusal abandons the draft without a write.
   A changed service, dentist, date, or time invalidates confirmation and requires a new summary.
   Bind authorization to the stored proposal revision and exact details. A model's affirmative
   label is only an interpretation: code must also require the awaiting-confirmation stage,
   an unchanged pending summary, no conflicting preference update, and no escalation. A message
   such as "yes, but at 3 instead" changes the proposal and cannot authorize the earlier slot.
6. **Recheck and create.** Under the local booking guard, revalidate the selected slot and
   read availability immediately before creating. If it became busy, offer fresh alternatives
   and require selection and confirmation again; never silently substitute another slot.
7. **Verify and report.** Read back the event and match its operation reference, dentist/calendar,
   service, and start/end times. Only a matching active event permits a booking-success reply.
   Use backend-rendered booking outcomes so a later LLM failure cannot obscure a completed write.

Keep transactional fields explicit: preferences, candidates, selected slot, pending summary,
confirmation state, workflow stage, booking operation reference, event ID, and verified result.
The exact Python schema and function boundaries will be introduced in small implementation steps.

Relative dates such as "tomorrow" use an injected current time in the configured clinic
timezone, with fixed clocks in tests. Ambiguous dates require clarification. The current
clinic YAML says `America/Sao_Paulo`; V2 must not silently replace it with the user's timezone.
Review that existing choice before calendar integration. Search horizon, time-window meanings,
slot spacing, and result count must be explicit demo settings, not model-invented clinic facts.

An unrelated FAQ can preserve the draft, but its answer cannot act as a booking confirmation.
Escalation takes precedence over scheduling, clears pending authorization, and returns the
configured guidance without a write. Returning to scheduling requires a fresh summary and
confirmation. Abandoning a draft never cancels an already created event.

## CalendarService and booking guarantees

The minimum capabilities are: read busy intervals, create an event with a stable operation
reference, and retrieve an event to verify/reconcile it. The mock must model shared busy
intervals and failures, including "event created but response lost," rather than always
returning success. Deterministic scheduling code applies clinic rules in both modes.

- Generate a server-owned operation reference for the exact booking proposal before writing.
  Repeated confirmation, request retries, or workflow retries reuse that reference. They must
  not generate another event for the same operation.
- Calendar write functions must be safe if invoked again with the same operation. In-memory
  workflow state is not proof that an external write happened exactly once; reconcile provider
  state before any retry after an uncertain outcome.
- Keep in-progress, verified, definitely failed, and unknown outcomes distinct. A timeout
  after submission is an unknown outcome, not evidence that creation failed.
- Reconcile an unknown result using the same event/operation reference. Until resolved,
  block replacement booking writes in that conversation and explain the uncertainty.
  Never retry with a fresh reference just because verification failed.
- A repeated confirmation after verified success returns the known result. It cannot start
  another booking unless the patient explicitly begins a new appointment request.
- Protect the recheck/create sequence against competing requests inside the single API
  process. Two conversations must not both book the same dentist's overlapping slot there.

For Google, use an explicit dentist-to-test-calendar mapping and an event ID derived from
the operation reference, following Google's ID rules. Retrieve and validate an existing
event when recovering the same operation. Use free/busy reads for occupied intervals;
Google does not supply the clinic's appointment-slot rules.

These are bounded V2 guarantees. In-memory conversation state and operation tracking disappear on
restart; existing Google events remain. A new conversation is not a verified patient identity,
so cross-conversation duplicate patient requests are not reliably identifiable. Google
availability reads and event creation are separate operations; local locks cannot exclude
another calendar writer. V2 does not promise atomic reservations, exactly-once delivery,
multi-worker coordination, or automatic restart recovery. Document manual reconciliation
for uncertain writes after a restart; durable recovery belongs to V3.

## Google Calendar phase

Only begin after the mock journey and failure cases work. Use dedicated test calendars
and fictional data, with local developer authorization and credentials outside Git. Do not
default to the account's primary calendar or send invitations, emails, or reminders.

Choose and document the authorization flow/scopes during this phase. The Google adapter
must satisfy the same CalendarService behavior without changing the workflow or public API.
Keep live checks opt-in and outside ordinary pytest execution; document how to inspect and
remove only events created by a test run. Mock mode remains runnable without Google credentials.

### Read-only Streamlit preview

The local setup screen starts a separate OAuth flow through FastAPI using a Web application client.
The Google token stays in API memory, tied to the Streamlit session, and expires without a stored
refresh token. Google calendar-list and free/busy scopes let the setup screen display available
secondary calendars and store a temporary dentist-to-calendar assignment. FastAPI excludes the
primary calendar and keeps each selection scoped to its own session.

The preview reads the assigned calendar for the chosen clinic day, validates the busy response,
and feeds that exact snapshot into AvailabilityService. Streamlit displays the busy intervals and
the result for an exact service/start time. Failed Google reads produce an error and cannot appear
as free time. The preview makes read-only calls. Chat uses the in-memory mock by default.
See [the local setup instructions](../README.md#check-a-google-test-calendar-in-streamlit).

On November 30, 2026, Streamlit showed Ana assigned to **Dra. Ana**. The live preview returned
these results for **Initial consultation** on December 1, 2026 (`America/Sao_Paulo`):

| Requested start | Google busy times shown | Streamlit result |
| --- | --- | --- |
| 10:00 | 10:00–11:00 | That appointment time is unavailable. |
| 11:00 | 10:00–11:00 | 11:00–11:30 is available for Initial consultation. |

The developer also confirmed completing the Cleaning checks at 10:00 and 11:00 and verifying
the saved assignments for Bruno (**Dr. Bruno Lima**) and Carla (**Dra. Carla Mendes**).

### Google Calendar adapter

`GoogleCalendarService` takes an access token and an explicit mapping of dentists to dedicated
test calendars. It shares the preview's free/busy reader. Before its first insert, it looks for
the operation's event and verifies that the target is an owned secondary calendar. It derives
the Google event ID from the operation UUID and writes the operation, dentist, and service IDs
as private event properties. Events contain a fixed fictional title, exact start and end, and
disabled default reminders. The insert omits guests and uses `sendUpdates=none`.
[Google event insertion](https://developers.google.com/workspace/calendar/api/v3/reference/events/insert)

The adapter resolves a duplicate ID by reading the event and comparing its details. A lost
response or unreadable insert result leaves the operation uncertain. The existing BookingService
reads the event back and verifies its exact details before reporting success. Offline tests cover
that guarded path, one insert across repeated confirmation and lost-response recovery, and
rejection of a primary calendar. [Google Calendar API errors](https://developers.google.com/workspace/calendar/api/guides/errors)

### Opt-in Google booking runtime

Setting `GOOGLE_CALENDAR_TEST_CALENDARS` at startup selects the Google adapter for both
availability and booking. The map supplies one distinct secondary test calendar ID for each
configured dentist. OAuth requests `calendar.events.owned` in addition to calendar listing
and free/busy. Sign-in completes only when the connected account has owner access to each
configured secondary calendar. The setup page uses those same assignments for its preview.
[Google Calendar OAuth scopes](https://developers.google.com/workspace/calendar/api/auth)

The localhost chat route accepts the temporary Streamlit setup session header in Google mode.
FastAPI binds that session for the synchronous turn, and every provider call checks its
current authorization. The chat and booking services remain shared across turns, preserving
the conversation lock and per-dentist check/insert/read-back lock. Conversation history is
scoped to the authorized Streamlit session. Missing or unusable authorization
blocks the turn before model interpretation. See [the booking setup instructions](../README.md#book-a-fictional-appointment-on-a-google-test-calendar).

An optional local refresh-token file enables offline OAuth access for the single-operator demo.
The file is outside Git with owner-only permissions, bound to the OAuth client and dedicated
calendar map. A fresh browser session explicitly restores the saved connection. An expired
access token renews during use, and the renewed grant must still cover the configured scopes
and owned calendars. Google revocation or access expiry clears an unusable saved grant.
Disconnect clears the local credential and sessions sharing it. Conversation and booking
operation history still live in memory. See [saved connection setup](../README.md#save-the-local-google-connection).

Offline Streamlit coverage selects an exact offer, proves selection alone performs no insert,
confirms and reads back one Google event, then repeats the confirmation without another insert.
It also verifies restoring across an API restart, refreshing on expiry, and clearing the
saved connection on disconnect or invalid grant.

On December 1, 2026, the live Streamlit chat rejected a cleaning with Ana at 10:00 on
December 4, which overlaps her Google busy block. The backend recorded zero offers and no
booking attempt. A subsequent reply update renders the requested service, dentist, date,
and time for an exact request with no match. Offline English and Portuguese cases also
verify that a time-only correction to 11:30 retains the other preferences.

Later on December 1, the live chat verified a booking for Ana. An independent Google Calendar
read found one confirmed **Big Smile Clinic demo appointment** on **Dra. Ana** on
December 4, 2026, from 14:00 to 14:45 (`America/Sao_Paulo`), with zero attendees. That
earlier demo appointment remains on Ana’s test calendar.

### Demo booking recovery and cancellation

Mock mode supports cancelling the current verified demo booking from the same conversation.
Google mode also supports recovering active app-created test bookings across API restarts.
An explicit lookup pages the configured owned secondary calendars and recognizes each booking
by its app event ID, private operation/service/dentist metadata, and exact interval. Busy
fixtures and cancelled events are excluded. Recovered records remain separate from the current
booking draft. [Google Calendar event listing](https://developers.google.com/workspace/calendar/api/v3/reference/events/list)

The model proposes a cancellation request using a saved operation ID or a public demo
reference. Python issues a
separate confirmation summary with the saved service, dentist, exact interval, and reference.
Only a later confirmation of that summary can cancel the event. Decline discards the
summary, and escalation takes priority. API restarts clear the conversation and pending consent.

BookingService holds the same dentist lock for cancellation as for creation and records
uncertainty before writing. The Google adapter checks the owned secondary calendar, exact
event details, and absence of guests or recurrence. It sends a conditional delete with
`If-Match` and `sendUpdates=none`. A fresh read must show the same event as cancelled or
absent for the backend to report verified cancellation. After an uncertain write, follow-up
checks read the same record without issuing another delete. [Google conditional modification](https://developers.google.com/workspace/calendar/api/guides/version-resources) · [Google event deletion](https://developers.google.com/workspace/calendar/api/v3/reference/events/delete)

Offline tests cover consent binding, a declined and stale summary, a lost response followed by
recovery, a changed Google event version, and repeat checks with one delete. Recovery tests
cover pagination, unrelated fixtures, an API restart, an exact public reference, and checking
an uncertain cancellation from another authorized chat. A live calendar read recovered the
December 4 booking on Dra. Ana. A fresh chat generated its cancellation summary with scripted
interpretation.

The developer completed a fresh live Streamlit booking and cancellation check on December 1.
The backend recorded one verified creation for the conversation, a follow-up with no booking
write, and a verified cancellation. A separate Google read found a single app-created event
on Bruno’s test calendar for December 2 at 10:00 (`America/Sao_Paulo`), with status
`cancelled`. A free/busy query returned no busy intervals over its former 10:00–10:30 slot.
The developer reported the repeat-confirmation check worked.

## Out of scope

- V3: LangGraph migration, PostgreSQL, durable checkpoints/business records, patient
  verification, patient appointment lookup, rescheduling and authenticated patient cancellation,
  and multi-agent orchestration.
  Internal event retrieval for V2 verification is not a patient-facing lookup feature.
- V4: WhatsApp, Redis/Celery, Docker, cloud deployment, and operational messaging/reminders.
- RAG, MCP, payments, medical records, staff dashboards, recurring/group appointments,
  resource/chair scheduling, and a full dentist shift/holiday management system.
- Production patient use, distributed booking guarantees, and clinical validation.

## Learning steps

Each item is a milestone to split further when necessary. Implement one understandable
step, explain its request/data flow, verify it, and stop for review.

0. **Sequence confirmed:** Python scheduling in V2; LangGraph, PostgreSQL, and multi-agent
   orchestration in V3, in that order. Calendar layout and patient-reference proposals remain
   for review before their own implementation steps.
1. **Complete:** introduce typed in-memory conversation state (step 1.1) and explicit Python
   workflow stages driven by validated booking intent (step 1.2), behind ConversationService.
   Existing tests verify history, isolation, FAQ behavior, escalation, and failed-turn handling.
2. **Implemented:** structured preference extraction, validation, corrections, and missing-detail
   questions. Step 2.1 extracts and validates the service; its follow-up supplies saved stage
   and service explicitly to Claude. **Step 2.2 complete:** dentist preference and configured
   compatibility, including explicit any, clearing, corrections, and per-turn context.
   **Step 2.3 complete:** date/date-range updates, clinic-clock context, and past-date validation.
   **Step 2.4 complete:** time periods, exact/inclusive windows, explicit any time, corrections,
   and clinic-local elapsed-time validation. **Step 2.5 complete:** deterministic missing-field
   and compatibility assessment after preference validation. Preserve keep/set/clear semantics,
   including the difference between an unspecified dentist and an explicit "any dentist."
   **Step 2.6 complete:** localized backend first-missing-field questions, configured eligible
   dentist names, and preserved specific clear clarifications. Live-model accuracy remains unproven.
3. **Implemented:** step 3.1 adds the CalendarService read contract, concrete UTC intervals,
   working mock reads/failures, and an offline demonstration. Step 3.2 adds bounded slot calculation
   with clinic rules/preferences and explicit demo settings. Step 3.3 connects checked mock-backed
   offers and distinct search outcomes to chat, including stored candidates/check timestamps.
   Implementation of this read/offer milestone is complete; live-model evaluation remains pending.
4. **Steps 4.1–4.2 implemented:** selection, exact summary, bound confirmation, refusal, and draft
   abandonment, without writes. ready_to_book records approval only; it is not a booking result.
5. **Complete for mocks:** creation/retrieval, stable operation references, definite/uncertain
   failures, verification, dentist locks, complete-turn serialization, canonical operation binding,
   backend outcomes/model context, explicit separate requests, and guarded chat booking/recovery.
   Offline HTTP/adapter and actual Streamlit lost-reply retry checks pass. Live interpretation
   evaluation and Google checks remain in the following milestones.
6. **Complete:** Google authorization and live availability on dedicated test calendars,
   followed by confirmed booking, cancellation, and recovery of an existing event after restart.
7. **Complete:** fictional end-to-end evaluations, decisions, limitations, setup, and
   clean-checkout verification for the annotated V2 tag.

## Acceptance checklist

Evidence includes offline tests, the [live model evaluation](v2-evaluation.md) with mock
calendars, and the [live Google test-calendar checks](#google-calendar-phase).

- [x] Streamlit and the existing chat/health API remain usable; FAQs, language, conversation
  isolation, new-conversation behavior, and configured escalation continue working.
- [x] Typed conversation state persists between turns in the same process without LangGraph
  or graph checkpoints; restart limitations are demonstrated and documented.
- [x] Python workflow transitions preserve service updates, state context, FAQ/escalation behavior,
  isolation, and accepted-state preservation after failed turns.
- [x] Preferences are extracted and corrected in Portuguese and English; ambiguous dates,
  missing details, unsupported services, and incompatible dentists get clarification.
- [x] Only future, non-overlapping slots fitting configured hours, duration, and dentist
  eligibility are offered; empty results and read failures have distinct replies.
- [x] Selection alone, vague consent, refusal, changed preferences, escalation, and attempts
  to bypass confirmation cannot trigger creation.
- [x] A confirmed mock appointment is rechecked, created, retrieved, and verified before success.
- [x] A slot taken after the offer causes fresh alternatives and fresh confirmation.
- [x] Repeated/concurrent confirmations and concurrent competing conversations satisfy the
  documented single-process duplicate and overlap protections.
- [x] Definite write failure and creation-with-lost-response are exercised; verification
  failure cannot produce false success or a blind replacement booking.
- [x] A lost HTTP reply followed by a retry returns the verified booking without another event.
- [x] The same journey works from Streamlit against Google test calendars; inspect the matching
  event and verify repeated confirmation leaves one event for that operation.
- [x] Offline tests require neither API keys nor network; live LLM/calendar checks are opt-in.
  Behavioral evaluations use declared functional expectations; style judgments stay advisory.
- [x] README and V2 decisions explain setup, mock/live modes, request flow, credentials,
  demo configuration, cleanup, and limitations; dependencies install from a clean checkout.

## References

Agreed project direction: [four-version roadmap](../documents/02_FOUR_VERSION_ROADMAP.md) and
[V1 handoff](v1-decisions.md#v2-handoff). V2 uses Python scheduling; V3 introduces LangGraph
before durable PostgreSQL state and multi-agent orchestration.

Provider mechanics checked while drafting: [Google free/busy](https://developers.google.com/workspace/calendar/api/v3/reference/freebusy/query),
[event creation and custom IDs](https://developers.google.com/workspace/calendar/api/guides/create-events),
and [event retrieval](https://developers.google.com/workspace/calendar/api/v3/reference/events/get).
These explain provider operations; the confirmation and safety rules above are our design choices.

The date/time schemas use the `date` and `time` string formats supported by
[Claude structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs).
Range ordering, local-time constraints, past-date/time checks, and update application remain
application validation rules.

## Execution record

- Step 2.2: added validated dentist updates, explicit accepted dentist preference, and Python
  compatibility checks over merged service/dentist choices. Extended prompt state and evaluation
  evidence; documented current behavior in README and CLAUDE.md.
- Verification: 132 offline tests, Ruff lint/format checks, whitespace checks, and an offline
  adapter/service demonstration. These implementation checks used no live model or calendar calls.
- Implementation and tests committed in `eb406a9`. Local VS Code debug launch profiles remain
  Git-ignored; personal `temp/` notes and `.claude/` commands remain untracked.
- Next for review: date/date-range extraction in the configured clinic timezone, followed by
  time preferences in a separate step. V2 remains in progress.

### Step 2.3 — 2026-11-17

- Added DatePreference/DatePreferenceUpdate, date state, adapter transport, prompt instructions,
  and JSON evaluation evidence. Kept the existing single Claude call and public chat contract.
- Added an injectable aware clock, clinic-local request context, today/past-date validation,
  expired-range rechecking, and a backend-rendered clarification without changing other valid
  preferences. Extended offline tests and updated README/CLAUDE.md.
- Verified 169 offline tests, Ruff lint/format, whitespace checks, and a scripted four-turn
  adapter/service demonstration. No live model/calendar calls were made for this step.
- Next for review: time-of-day/time-window extraction. Calendar tools and booking remain later.

### Step 2.4 — 2026-11-18

- Added TimePreference/TimePreferenceUpdate, saved time state, adapter transport, explicit demo
  period context, prompt instructions, and JSON evaluation evidence within the existing Claude call.
- Added elapsed-time checking for today-only dates after merging updates, including retained-time
  rechecking, partially elapsed windows, and backend clarifications. Kept other valid preferences,
  failed-turn atomicity, FAQ preservation, escalation priority, and the public API.
- Verified 243 offline tests, Ruff lint/format, whitespace checks, and a scripted five-turn
  adapter/service demonstration. No live model/calendar calls were made for this step.
- Implementation and tests committed in `03a15ca` after review.
- Next for review: deterministic preference completeness checks, with backend missing-detail
  questions in a separate slice. Calendar tools and booking remain later. V2 remains in progress.

### Step 2.5 — 2026-11-18

- Added a pure assessment function and immutable PreferenceStatus result with ordered missing
  fields, configured service/dentist conflicts, and derived completeness. Explicit any, named
  periods, date ranges, exact times, and windows count as answered preferences.
- Integrated assessment after merged preference validation on booking turns; centralized the
  existing compatibility decision and added safe log field codes without storing a duplicate flag.
- Verified 271 offline tests, Ruff lint/format, whitespace checks, and a scripted four-turn
  adapter/service demonstration. No live model/calendar calls were made for this step.
- Implementation and tests committed in `5877aa0` after review.
- Next for review: backend missing-detail questions using the assessment. Calendar reads,
  selection, confirmation, and booking remain later. V2 remains in progress.

### Step 2.6 — 2026-11-18

- Added PT/EN questions for the first missing service/dentist/date/time preference, using
  configured eligible dentist names and preserving explicit any versus unanswered choices.
- Integrated question selection after validation, with existing guidance priority and specific
  clear clarifications preserved. Added nullable booking_answer to the same Claude response so
  mixed clinic answers are retained before the backend question; no extra model call or public
  API field. Saved/returned/evaluated replies match what the patient sees.
- Verified 306 offline tests, Ruff lint/format, whitespace checks, and a scripted eight-turn
  adapter/service demonstration. No live model/calendar calls were made for this step.
- Implementation and tests committed in `3409b72` after review. Each feature commit's exact
  snapshot independently passed its offline suite and Ruff checks before committing.
- Next for review: mock CalendarService reads, then slot calculation. Selection, confirmation,
  and booking remain later. V2 remains in progress.

### Step 3.1 — 2026-11-18

- Added TimeInterval, CalendarService/CalendarError, and MockCalendarService with explicit
  dentist registration, UTC-normalized half-open ranges, clipped/sorted busy reads, empty/read
  failure distinction, and copied seed/results behavior. No calendar write methods were added.
- Added a standalone offline demonstration using clinic configuration and fictional seeded
  busy periods. ConversationService, prompts, the public API, and Streamlit are unchanged.
- Verified 344 offline tests, Ruff lint/format, whitespace checks, and the mock demo. No live
  model/calendar calls, commits, or pushes were made for this step.
- Next for review: deterministic slot calculation using clinic hours/duration, date/time
  preferences, and mock busy intervals, followed by chat offers. V2 remains in progress.

### Step 3.2 — 2026-11-18

- Added strict demo SchedulingConfig/YAML, immutable AppointmentSlot candidates, and
  AvailabilityService.find_slots over an injected CalendarService and captured aware clock.
- Applied eligibility, bounded dates, clinic hours/duration, future starts, grid/exact-time
  rules, local preferences, UTC overlap, stable global ordering, and result limits. Kept
  invalid inputs, empty results, and calendar read failures distinct, without reservations.
- Added a standalone offline slot demo. Verified 397 offline tests, Ruff lint/format,
  whitespace checks, and the demo. No live model/calendar calls, commits, or pushes for this step.
- Next for review: mock availability offers in chat, including stored candidates and distinct
  search-error/no-slots/read-error replies. Selection, confirmation, and booking remain later.

### Step 3.3 — 2026-11-18

- Wired empty per-configured-dentist mock calendars and AvailabilityService into API startup
  and the evaluation runner. Required explicit availability injection in ConversationService.
- Added offering_slots, exact saved candidates/check timestamps, backend localized demo offers,
  distinct no-slot/search-error/read-error replies, horizon limits, and safe outcome/count logs.
- Preserved FAQ snapshots, escalation priority, actual reply history, mixed clinic answers,
  and failed-model atomicity; invalidated old offers on corrections or handled search failures.
- Verified 427 offline tests, Ruff lint/format, whitespace checks, and an eight-turn scripted
  API/adapter/service/mock demonstration. No live model/calendar calls, writes, commits, or pushes.
- Next for review: slot selection and an exact summary, without writes. Confirmation/refusal/
  abandonment and guarded booking follow in later slices. V2 remains in progress.

### Refactor after step 3.3 — 2026-11-18

- Split the large conversation module into ConversationService for the message lifecycle,
  SchedulingWorkflow for turn decisions, and PreferenceResolver for draft updates/validation.
- Preserve accepted state/history until processing succeeds; retain the public constructor,
  replies, transitions, and existing availability behavior.
- Verified 429 offline tests, Ruff lint/format, and a 48-turn before/after comparison.
- Slot selection remains the next feature step; this change only reorganizes existing behavior.

### Step 4.1 — 2026-11-19

- Added typed keep/set/clear selection proposals and required structured output, with a strict
  positive one-based option number. Resolve saved candidates into selected_slot/slot_selected
  and backend PT/EN exact summaries without a fresh search or altered option numbering.
- Preserved selection through FAQs and valid unchanged follow-ups; invalidated it on changed
  or expired preferences, handled search failures, and escalation. Kept ambiguous, out-of-list,
  missing, elapsed, and malformed model choices distinct, with no implicit replacement selection.
- Updated prompt snapshots, offer guidance, actual history, and serialized evaluation evidence.
- Verified 472 offline tests, Ruff lint/format, whitespace checks, and an eight-turn scripted
  API/adapter/workflow/mock demonstration with two busy reads and no network calls or writes.
- Next for review: confirmation/refusal/abandonment bound to the exact selected summary, with
  no writes yet. Calendar writes, duplicate protection, and Google integration remain later work.

### Debugging support — 2026-11-19

- Added configurable Streamlit request timeout: 70 seconds by default, zero disables it for
  local breakpoint sessions. Verified default, disabled, and custom timeout modes retain
  successful multi-turn display/history behavior. Latest offline suite: 475 tests.
- Added docs/debugging.md with an API/Streamlit walkthrough, model-versus-final reply inspection,
  state/history watches, and process-restart limits. Local ignored VS Code profiles start the
  API without reload and the frontend with no HTTP timeout. Model network timeout remains
  separate. No scheduling feature or booking stage was added.

### Structured-output compatibility fix — 2026-11-19

- A live debug request returned provider HTTP 400 because the raw Pydantic schema included
  `minimum: 1` for the slot option integer, which Claude's structured outputs do not accept.
  Existing SDK stubs did not enforce that provider restriction.
- ClaudeClient now uses the installed SDK's transform_schema helper for outgoing schemas and
  retains full AssistantDecision validation for returned output. Strict positive option-number
  checks and keep/set/clear invariants remain enforced in Python. No new dependency was added.
- Added a regression test inspecting the actual SDK request schema, alongside the existing
  invalid-number response tests. Latest verification: 476 offline tests and Ruff checks.
- Retry the live conversation after restarting the no-reload API. No live retry was made by
  the coding agent; the corrected request's live result remains to be observed in the debugger.

### Step 4.2 — 2026-11-19

- Added frozen BookingProposal revisions with server-generated UUIDs, required typed
  confirmation updates, awaiting_confirmation, and ready_to_book. Bound approval/refusal to
  the exact saved pre-turn summary and retained unchanged future slot, without calendar writes.
- New selections require fresh summary IDs and another confirmation turn. Corrections revoke
  pending/approved proposals; stale references cannot approve or discard a newer summary.
  FAQs preserve proposals, failures preserve accepted state/history, and escalation clears them.
- Matching refusal and explicit whole-draft abandonment clear scheduling fields while preserving
  history. A negative response with another time/option follows the correction path instead.
- Added backend PT/EN questions, approval and withdrawal responses, prompt snapshots, UUID
  validation, and evaluation evidence. Tightened booking_answer instructions for workflow actions.
- Verified 531 offline tests, Ruff lint/format, whitespace checks, and an eleven-turn scripted
  API/adapter/workflow/mock demonstration with three busy reads and no network calls or writes.
- Next for review: mock creation/read-back operations with stable references, then guarded
  recheck/create/verification and retry/unknown-result handling in separate slices. Sequential
  confirmation alone does not complete V2 or enable Google access or booking writes.

### Step 5.1 — 2026-11-19

- Added immutable CalendarEvent records and CalendarService mock creation/retrieval by stable
  caller-owned operation UUID. Same-operation retries return the existing event; conflicting
  details are rejected without changing it. Created active events appear in busy reads.
- Added an offline creation/read-back/repeat demo and event/availability tests. Updated
  README and CLAUDE.md. Chat remains at ready_to_book without writes or operation tracking.
- Verified 553 offline tests, Ruff lint/format, whitespace checks, and the demo, with no live
  model/Google calls. Implementation/tests/demo committed in `1688420` after review; no push.
- Next for review: definite versus uncertain mock write failures before guarded chat booking.

### Step 5.2 — 2026-11-19

- Added definite CalendarWriteRejected and uncertain CalendarWriteUnknown creation outcomes,
  plus copied/validated one-use mock failures keyed by operation UUID. Rejection writes nothing;
  lost response stores the event, allowing read-back recovery under the same reference.
- Added offline failure/recovery tests and scripts.try_mock_calendar_failures. Updated README
  and CLAUDE.md. Chat has no write/recovery path; workflow operation tracking remains pending.
- Verified 565 offline tests, Ruff lint/format, whitespace checks, and the offline demo.
  No live model/Google calls or chat writes were made. Implementation/tests/demo committed
  in `1a9d541` after review; no push.
- Next for review: typed booking-operation tracking and deterministic read-back verification.

### Step 5.3 — 2026-11-19

- Added immutable BookingOperation records binding a stable operation UUID to an exact
  BookingProposal, explicit status, and any known event ID. Added read-back verification that
  only marks exact active matches verified; missing/mismatched/failed reads remain unknown.
- Added scripts.try_booking_verification and offline tests for exact/mismatched data, record
  validation, immutable snapshots, failed-read recovery, and operation reuse after response loss.
  Updated README and CLAUDE.md. Chat remains unchanged at ready_to_book without writes.
- Verified 595 offline tests, Ruff lint/format, whitespace checks, and the offline demo.
  No live model/Google calls were made. Implementation/tests/demo committed in `6083f30`
  after review; no push.
- Next for review: guarded standalone mock booking execution before chat integration.

### Step 5.4 — 2026-11-20

- Added standalone BookingService.execute over approved backend state, with per-dentist locks,
  remembered proposal-bound operations before I/O, exact revalidation/recheck, guarded creation,
  and verified/cached/reconciled outcomes. Accepted conversation state/history remain unchanged.
- Reused availability candidate validation for exact selected-slot checks without offer limits.
  Added scripts.try_guarded_booking and offline tests, including real competing threads and
  preservation/recovery after unexpected exceptions. Updated README and CLAUDE.md.
- Verified 644 offline tests, Ruff lint/format, whitespace checks, and the guarded-booking demo.
  No live model/Google calls or chat writes were made. Implementation/tests/demo committed
  in `8356eee` after review; no push.
- Next for review: per-conversation turn serialization before operation binding/chat integration.

### Step 5.5 — 2026-11-20

- Serialized complete ConversationService turns per ID, with a short lock-registry guard and
  independent execution across conversations. Capture state/time only after entering the turn
  lock; release the turn lock after state/history application or any failure.
- Added scripts.try_conversation_serialization and threaded tests for fresh state/history/clock,
  independent conversations, and release after provider, validation, workflow, and clock errors.
  Updated README, CLAUDE.md, and debugger function-location guidance.
- Verified 651 offline tests, Ruff lint/format, whitespace checks, and the offline demo.
  No live model/Google calls, chat writes, commits, or pushes were made in this step.
- Next for review: conversation-wide booking-operation binding before enabling chat writes.

### Step 5.6 — 2026-11-20

- Bound BookingOperation to canonical ConversationState before calendar I/O. Preserve it across
  draft changes, stale state application, withdrawal, escalation, and failures. Guard replacement
  execution by reconciling the bound operation or returning its known verified result.
- Kept draft/history atomicity separate from immediate calendar bookkeeping, and made withdrawal
  replies truthful about retained verified/uncertain results. Added operation-binding demo/tests;
  updated the guarded-booking demo, README, CLAUDE.md, and debugger notes.
- Verified 675 offline tests, Ruff lint/format, whitespace checks, and the offline demo.
  No live model/Google calls, chat writes, commits, or pushes were made in this step.
- Next for review: backend booking-outcome replies/model context before guarded chat integration.

### Milestone 5 completion — 2026-11-20

- Completed the remaining mock journey in one step at the developer's request: enabled guarded
  chat writes, backend verified/unknown/failure/stale-slot replies, operation/history snapshots,
  explicit bound separate requests, and known-status fallback after later interpretation failure.
- Added the offline HTTP/real-adapter SDK-stub demo, actual Streamlit lost-delivery retry,
  threaded active-chat cases, fault/recovery scenarios, and opt-in PT/EN evaluation definitions.
  The runner records actual states and enforces declared stage/operation expectations.
- Updated README, CLAUDE.md, debugger guidance, and stale demo descriptions. No live model or
  Google calls, commits, pushes, or release tags were made. Next: milestone 6 Google test calendars;
  final live evaluations, decisions, clean checkout, and release work remain milestone 7.
- Verified 730 offline tests, Ruff lint/format, whitespace checks, and the complete mock-chat
  demo. Two demo events are verified after repeats and a forced uncertain-result recovery;
  the ten scripted SDK calls make no network requests.
