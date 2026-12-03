# CLAUDE.md

Guidance for Claude when working in this repository.

## Project

Dental clinic AI assistant for a **fictional** clinic ("Big Smile Clinic"), built as four incremental versions in **one repo**, each tagged (`v1.0` … `v4.0`) and runnable on its own.

- **Read first:** `documents/01_PROJECT_CONTEXT.md`, `documents/02_FOUR_VERSION_ROADMAP.md`, `documents/03_ARCHITECTURE_AND_LLM_HANDOFF.md`.
- **Current release is V2 (`v2.0`).** It has guarded mock and Google test booking, cancellation, and active-event recovery. See `docs/v2-scope.md` for acceptance evidence and `docs/v2-evaluation.md` for the bilingual live evaluation. V1 remains available at `v1.0`.
- V2 uses explicit typed conversation state and ordinary Python scheduling functions. LangGraph, PostgreSQL, and multi-agent orchestration are V3; introduce them in that order. WhatsApp, Redis, Celery, Docker and AWS are V4.

## How to work with the developer

The developer is a data scientist learning AI engineering and preparing for interviews. They must be able to explain every design choice.

- **One small step at a time.** Implement a single step, verify it, explain it, then stop for review. Never batch several steps.
- **Minimal code, senior practices.** No speculative abstractions, no empty folders.
- **Explain the why.** For each step: what was built, how a request or data flows through it, key design choices and the main alternative. Use short code excerpts and real outputs (run the code; don't guess output).
- When a trade-off matters, recommend one option and say why; don't list every alternative.
- Extras (evals, safety nets, hardening) go as separate steps **after** the simple version works.

## Architecture (V1)

```
Streamlit → FastAPI route → ConversationService → LLMClient → Claude
(display)   (HTTP only)    (app logic, no HTTP)   (adapter)
```

| Path | Responsibility |
|---|---|
| `config/clinic.yaml` | All clinic facts (hours, dentists, services, policies). The bot may only state facts from here |
| `app/core/clinic_config.py` | Pydantic models + `load_clinic_config()`; validates the YAML at load (fail fast) |
| `app/core/settings.py` | Settings from env vars / `.env` (`pydantic-settings`) |
| `app/core/scheduling_config.py`, `config/scheduling.yaml` | Validated explicit demo search horizon, spacing, and result limit |
| `app/schemas/` | API contract (`ChatRequest`, `ChatResponse`) |
| `app/schemas/conversation.py` | V2 conversation history, editable draft/stage, independent retained booking_operation, and verified completed_bookings |
| `app/schemas/appointment.py` | V2 preference proposals/values, demo period bounds, and immutable AppointmentSlot candidates with exact intervals |
| `app/api/routes.py` | Thin routes; service injected with `Depends()` |
| `app/services/conversation.py` | Channel-independent entry point: serialize complete turns per conversation, capture clock, call LLM, run workflow, commit state/history, and log metadata |
| `app/services/scheduling/workflow.py` | SchedulingWorkflow routes escalation/FAQ/booking, chooses follow-up/search replies, and returns a proposed TurnOutcome |
| `app/services/scheduling/preference_updates.py` | PreferenceResolver merges and validates proposals on a detached booking draft, returning completeness and clarification data |
| `app/services/scheduling/preferences.py` | Pure completeness/compatibility assessment and localized missing-detail/conflict/expired-preference replies |
| `app/schemas/booking.py` | Immutable BookingOperation: operation UUID, exact proposal, status, and known event ID; saved on canonical conversation state before calendar I/O |
| `app/schemas/calendar.py` | Immutable UTC TimeInterval values with inclusive starts/exclusive ends, and CalendarEvent records with operation/event IDs, exact details, and status |
| `app/services/booking/service.py` | Shared BookingService: require approved state, serialize by dentist, remember operations, recheck/create/verify, and reconcile repeats without new writes |
| `app/services/booking/turn.py` | Execute accepted booking actions on canonical state and select final verified/unknown/failure replies |
| `app/services/scheduling/booking_replies.py` | PT/EN backend booking outcomes grounded in operation records, with demo references |
| `app/services/booking/verification.py` | Read back an operation and compare exact active event details, returning a detached verified/unknown record without writes or retries |
| `app/services/calendars/calendar.py` | CalendarService busy/create/retrieve contracts and mock; registered dentists, busy reads including created events, stable operation repeat protection, and read/write failure simulation |
| `app/services/scheduling/availability.py` | AvailabilityService.find_slots/is_slot_available: shared exact candidate validation, bounded offers, and selected-dentist rechecks through CalendarService |
| `app/services/scheduling/slot_offers.py` | Backend PT/EN demo options, exact selection summaries, invalid-choice and search/read outcomes |
| `app/services/scheduling/slot_selection.py` | Resolve/retain exact saved choices, create fresh summary revisions, and render confirmation questions without calendar reads |
| `app/services/scheduling/confirmation.py` | Bind approval to an unchanged pre-turn proposal, discard refused/abandoned drafts, and clear scheduling fields |
| `app/services/escalation.py` | Selects configured guidance from a validated LLM decision; never matches symptom keywords |
| `config/escalation.yaml` | Portuguese/English urgent and emergency templates, rendered with contacts from clinic config |
| `app/llm/client.py` | Provider-neutral `LLMClient` abstract base class, `ChatMessage`, `LLMResult`, `LLMError` |
| `app/llm/claude.py` | The only module that imports the `anthropic` SDK |
| `tests/` | Unit tests; must never call the network or need an API key |
| `scripts/` | Manual, opt-in scripts that may call the live API |

## Key decisions (don't silently change)

- **The LLM proposes, the backend executes.** Python gates all calendar writes. Never report availability or booking that code has not verified. Confirmation is bound to a saved exact pre-turn summary, never inferred from model prose alone.
- ConversationService owns state/history and serializes each entire turn under a per-ID threading.Lock. Capture state/time only after acquiring it. Different IDs proceed independently. Locks release on errors; the brief registry lock never covers LLM/calendar I/O. This is one-instance coordination, not FIFO ordering, request deduplication, or cross-process safety.
- SchedulingWorkflow/PreferenceResolver validate changes on a detached draft. ConversationService applies accepted fields and stores the actual final backend reply. BookingService independently saves only operation bookkeeping to canonical state before calendar I/O; `_apply_state` must never copy booking_operation from a stale draft. Failed interpretation leaves accepted draft/history unchanged.
- API startup and the live evaluation runner share one CalendarService between AvailabilityService and BookingService, using the same SchedulingConfig. Both default to empty-per-dentist mocks. Setting the local test-calendar map opts the API into Google test booking with localhost Streamlit OAuth authorization. ConversationService's optional booking dependency enables writes; omitting it retains read-only mode ending at ready_to_book for foundation tests/demos.
- Require service, specific/explicit-any dentist, inclusive date/range, and time/period/explicit-any. Unspecified is distinct from any. Validate configured IDs and service eligibility, keep incompatible choices unresolved, and ask one missing-detail question in service/dentist/date/time order. Retain a separate model booking_answer before backend questions/results where appropriate. No keyword-based booking or symptom interpretation.
- Dates/times use the injected aware clinic clock. Clear past dates and fully elapsed time preferences for today-only requests; retain partially future windows. Time-only changes invent no date. Date changes revalidate time. Demo periods: morning [00:00,12:00), afternoon [12:00,18:00), evening [18:00,end of day). These describe start preferences, not clinic opening hours. Ambiguous corrections use clear plus model clarification.
- Availability uses configured hours, duration, timezone, future starts, and demo search horizon/grid/limit. Exact starts are not rounded. Broad windows filter an opening-anchored grid; full duration must fit hours. Sort by UTC start then dentist ID. UTC elapsed durations and local round trips handle DST. CalendarError/invalid-search/no-slots have distinct backend replies; no partial offer list escapes failed reads.
- Save exact candidate_slots and slots_checked_at in UTC. FAQs keep snapshots without rechecking; corrections, escalation, or handled search errors clear obsolete offers/selection. Selection resolves a strict positive one-based number against saved offers without reordering/researching. Missing/elapsed options trigger new collection/search without choosing a replacement. No offer-age TTL is used; options are unreserved.
- Selection creates a fresh immutable BookingProposal UUID and awaiting_confirmation, even when selecting the same option again. Required ConfirmationUpdate keep/confirm/decline/abandon binds confirm/decline to that exact UUID. Bare consent, simultaneous selection/consent, changed preferences, stale IDs, nonbooking intent, or escalation cannot approve. Only unchanged complete saved future details reach ready_to_book, which records authorization, not success.
- BookingTurnService executes accepted booking actions before final history/HTTP response. BookingService holds a selected-dentist lock across exact revalidation, busy recheck, operation registration/creation/read-back; it captures fresh time after waits and before writing. Register/bind before I/O. Share one instance. Competing dentists remain independent. Raw CalendarService methods have no consent/clinic/booking-lock guarantees.
- BookingOperation binds a generated operation UUID to the exact proposal, status in_progress/verified/failed/unknown, and optional event ID (required for verified). Stable demo references derive from that UUID, independently of consent proposal IDs. Unknown/in-progress repeats only retrieve the original operation. Verified repeats use its cached result. No blind write retry or implicit replacement is allowed.
- verify_booking_operation reads by saved dentist/operation and compares operation, dentist, service, UTC interval, active status, and any known event ID. Exact matches verify; missing/mismatched/cancelled/failed reads remain unknown, preserving references. The verifier always reads afresh and never creates/retries; BookingService skips fresh reads for already verified cached repeats.
- CalendarWriteRejected means this call made no new write; CalendarWriteUnknown means it may have. Mock one-use UUID-keyed reject/response_lost simulation distinguishes both (lost response stores before raising). Busy/event reads fail for unknown/unavailable dentists; a successful missing lookup alone returns None. Created active events appear in sorted/clipped [start,end) busy reads. Same-operation creation with identical details returns the stored event; changed details reject.
- Final backend replies use booked only after verified read-back, booking_unknown for unresolved attempts, fresh offers/reselection/confirmation for occupied/invalid slots, and cleared authorization after definite failures. Failed revisions are terminal in the proposal registry; new approved revisions may try again. Unexpected adapter errors retain operation tracking and return an honest uncertain result, without logging raw provider data.
- clear_booking/corrections/refusal/abandonment/escalation retain calendar bookkeeping. Draft abandonment never cancels an event. Protected bindings route booking turns to their original result/reconciliation before any proposed replacement. A later LLM/domain-validation failure with a protected operation returns known backend status without accepting the failed message/history or starting I/O; other LLMError paths remain HTTP 503.
- A separate appointment requires structured BookingRequestUpdate(action=new, operation_id=current verified UUID), booking intent, no escalation, and keep selection/confirmation. Validate new preferences before archiving the verified result to completed_bookings and resetting the draft; keep proposals mean empty new preferences. New-request turns cannot select/approve simultaneously. Unknown booking or cancellation results block this transition.
- CancellationUpdate requests an exact summary, then confirms or declines its saved UUID in a later turn. Mock cancellation applies to the current booking in the same chat. Google mode can list and recover active app-created demo bookings from the configured calendars. BookingService shares its dentist lock and cancellation record across local chats, records uncertainty before submission, and verifies the exact event is cancelled or gone. Google deletion checks the event and uses its ETag. Repeat checks only read. Rescheduling and verified patient lookup remain V3.
- Every model request includes separate text history and fresh state: preferences, stage, candidates/check time, selection/proposal, operation, verified history, clinic clock/time periods, and calendar mode/booking_enabled. Both modes use fictional data. The model must label demo bookings and cannot invent verified details. Real-model interpretation accuracy remains a separate opt-in evaluation.
- **Validate boundaries with Pydantic:** clinic/scheduling YAML, HTTP bodies, and returned structured decisions. ClaudeClient sends `anthropic.transform_schema(AssistantDecision)` but validates responses against the full strict model. Do not weaken backend constraints to satisfy the provider schema subset.
- **Server owns history**, keyed by conversation_id. Clients send only ID and new text. In-memory state, locks, mock events, operation registry/history disappear on restart. No durable recovery, external-writer guard, authentication, or distributed guarantee is implied by V2's local demo.
- **Clinic facts belong in the system prompt**, sourced from validated config. No RAG/vector DB. Only app/llm/claude.py imports the official anthropic SDK, behind LLMClient. No LangChain/LangGraph in V2; V3 introduces LangGraph, then PostgreSQL, then multi-agent orchestration.
- Claude model/effort/timeouts/retries are configurable through Settings/.env. Check stop_reason before content and translate SDK errors to LLMError. Never make paid live calls without opt-in.
- Reply in Portuguese or English as appropriate. Administrative assistant only: no diagnosis. Escalation comes from one contextual LLM decision, never a keyword detector or extra classifier; validated backend PT/EN templates use configured contacts. Nobody is automatically notified. Failed model interpretation cannot supply new escalation recognition.
- Patient data is sensitive (Brazil's LGPD). Never log messages, personal details, raw calendar payloads, or provider exceptions containing appointment data. Normal chat logs use fixed metadata; demo calendar data is fictional.

## Commands

```bash
uv sync                                  # install dependencies
uv run pytest                            # all tests (offline)
uv run ruff check . && uv run ruff format --check .
uv run uvicorn app.main:app --reload     # API; Swagger at http://localhost:8000/docs
uv run python -m scripts.try_claude      # one live Claude call (needs ANTHROPIC_API_KEY in .env)
uv run python -m scripts.try_mock_calendar  # offline busy/empty/error calendar demo
uv run python -m scripts.try_mock_booking   # offline create/read-back/repeat demo
uv run python -m scripts.try_mock_calendar_failures  # offline rejected/unknown write demo
uv run python -m scripts.try_booking_verification  # offline operation state and verification demo
uv run python -m scripts.try_guarded_booking  # offline guarded creation/recheck/repeat demo
uv run python -m scripts.try_conversation_serialization  # offline simultaneous-turn demo
uv run python -m scripts.try_booking_operation_binding  # offline retention/replacement guard demo
uv run python -m scripts.try_chat_booking  # offline HTTP/adapter/mock booking and recovery
uv run python -m scripts.try_availability   # offline exact-slot calculation demo
```

Python 3.12, managed with `uv` (add packages with `uv add`, dev packages with `uv add --dev`). Ruff line length is 100. Every step must end with tests and lint passing.

## Git

- Commit or push **only when the developer asks**. One commit per step, with a message saying what changed and why.
- **Never add AI attribution**: no `Co-Authored-By: Claude` trailer and no "Generated with Claude Code" line in commits or PRs.
- Never commit `.env` or secrets. The repo is public on GitHub.
- Tag each finished version (`v1.0`, …) and confirm it runs from a clean checkout.

## Updating docs

After each step, update `README.md` (run instructions) and the active version's scope (currently `docs/v2-scope.md`) when relevant. Preserve completed V1 records; label later planning revisions explicitly. When a version is done, record decisions and lessons in `docs/vN-decisions.md`.
