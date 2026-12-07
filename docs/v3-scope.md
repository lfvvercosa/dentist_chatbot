# V3 scope

The [V3 roadmap](../documents/02_FOUR_VERSION_ROADMAP.md#v3--langgraph-durable-state-and-multi-agent-orchestration)
starts with LangGraph and in-memory checkpoints. The offline V2 release suite at `18f52c4`
is the behavior baseline.

## First slice

The first graph used two nodes under the per-conversation lock. `plan_turn` called the LLM adapter
and scheduling workflow. `complete_turn` applied the draft, ran guarded calendar actions, and saved
the backend reply. A protected booking operation could supply a recorded-status reply after an
interpretation failure. Other interpretation failures produced HTTP 503.

`InMemorySaver` uses `thread_id = conversation_id` as received by the service. The chat route
scopes the key to the calendar session for Google test guests and to the profile for signed-in
demo patients. The last accepted reply language is the checkpointed application state.
`ConversationState` holds messages and appointment state. Booking and cancellation operations
use the V2 guards. Model results and replies are carried in untracked channels during a turn.
Each HTTP request starts a new turn with the current message. The in-memory state and checkpoints
are lost when the API process restarts.

### Offline verification

All 761 tests passed against both the V2 baseline and the V3 development build. The offline
demo output matched exactly across both builds. It verified two bookings across ten turns,
including recovery after a simulated read-back failure.

- Run `uv run --offline --locked pytest -q` to exercise the V2 behavior suite through the graph,
  including the `/chat` contract, booking and cancellation guards, and conversation serialization.
- The booking fallback test checks that an English conversation retains its checkpoint language
  after a later Portuguese turn in another thread. It also checks that the failed turn adds no
  history or calendar write.
- Run `uv run --offline --locked python -m scripts.try_chat_booking` to see the same mock booking
  and recovery scenario as V2.

## Code layout

[`ConversationService`](../app/services/conversation.py) runs the LangGraph nodes and connects
the model, scheduling workflow, and booking service.

| Package | Responsibility |
| --- | --- |
| [`app/services/scheduling/`](../app/services/scheduling/) | Validate preferences and confirmation, search availability, and decide what to do next. |
| [`app/services/booking/`](../app/services/booking/) | Carry out approved calendar writes, then verify or reconcile the result. |
| [`app/services/calendars/`](../app/services/calendars/) | Calendar interface, mock and Google adapters, and Google connection setup. |
| [`app/persistence/`](../app/persistence/) | Store and load conversation snapshots and appointment records in PostgreSQL. |

## PostgreSQL restart recovery

Set `CONVERSATION_DATABASE_URL` to enable PostgreSQL. At startup, FastAPI creates the conversation
and appointment tables and runs LangGraph's checkpoint migrations.

| Table | Data |
| --- | --- |
| `dentist_conversations` | One JSONB snapshot per conversation with accepted messages, the scheduling draft, `booking_operation_id`, and `completed_booking_ids`. |
| `appointments` | One row per `operation_id` with the verified slot, dentist, service, provider event ID, booking and cancellation statuses, and any approved move awaiting verification. |
| `patients` | Local demo profiles with a fictional display name and a hashed session credential. |
| LangGraph checkpoint tables | The graph's checkpoints store the last accepted reply language under the conversation thread key. |

On startup, existing snapshots with embedded booking records are migrated to appointment rows and
rewritten to use operation IDs. The application loads those rows by ID when resuming a conversation.
When the database URL is unset, the app uses in-memory state and checkpoints.

For a local demo database, run:

```bash
docker run -d --name dentist-chatbot-db \
  -p 127.0.0.1:55432:5432 \
  -e POSTGRES_PASSWORD=dentist-local -e POSTGRES_DB=dentist_chatbot \
  -v dentist-chatbot-pg-data:/var/lib/postgresql/data postgres:15
uv sync --locked
```

Set the following in the local `.env`:

```dotenv
CONVERSATION_DATABASE_URL=postgresql://postgres:dentist-local@127.0.0.1:55432/dentist_chatbot
```

Send **“Quero uma limpeza”** through Streamlit, restart FastAPI, and send **“Qualquer dentista”**
in the same tab. The chatbot should remember the cleaning and ask for a date. A new conversation
ID starts a fresh draft. Google test guests also need the same calendar session for the same draft.

The service commits the appointment row and its conversation reference together before a calendar
write. It updates the same row after verification. If the API stops after the write, the next turn
can look up the same operation in a persistent calendar. The default mock calendar's events live in
the API process and disappear on restart.

To run the PostgreSQL integration tests, set `TEST_CONVERSATION_DATABASE_URL` to a local test
database where the user can create schemas, then run
`uv run --locked pytest -q tests/test_postgres_conversation.py`. The tests create and remove
their own schemas and use a fake Claude client.

## Demo patient profiles

With PostgreSQL enabled, open **Demo patient** in the Streamlit sidebar, enter a fictional name,
and create a profile. Book through the chat as usual, then click **View appointments** to see that
profile’s verified bookings and cancellation statuses.

**New conversation** starts a fresh chat under the same profile. Select **Show recovery code** and
save the code before leaving the profile. To return later or switch profiles, select **Continue as
guest**, then **Existing profile**. The picker shows saved profiles with short IDs to distinguish
duplicate names. Select a profile and enter its code, or enter the code by itself. Opening a
profile starts a new chat and makes its appointment list available. A FastAPI restart preserves
the profile, its appointments, and the validity of the code.

The backend resolves profile credentials separately from the model and associates new conversations
and appointments using their PostgreSQL `patient_id` fields. Older records stay associated with the
guest demo flow. Google test calendar access still requires its own connection and applies profile
ownership when listing calendar events.

## Interaction, scheduling, and reply

LangGraph coordinates three responsibilities under the existing conversation lock.

| Node | Responsibility |
| --- | --- |
| `interpret_and_triage` | Capture the clinic clock and ask Claude for a single structured decision. Urgent or emergency decisions select configured guidance, clear the scheduling draft and pending approvals, and go directly to `record_reply`. |
| `handle_scheduling` | Validate the decision against the saved draft and the same clinic clock. Use the existing scheduling and booking services for availability, exact confirmation, calendar actions, and read-back. |
| `record_reply` | Apply the final draft state, save the actual user and assistant messages, and return the reply through `/chat`. The accepted language is checkpointed here. |

If model interpretation or proposal validation fails, a protected operation supplies a recorded-status
reply in the last accepted language without reaching `record_reply`. Other interpretation failures
still produce HTTP 503. The clock, model decision, proposed outcome, and reply travel through
untracked graph channels. PostgreSQL snapshots and appointment rows remain the business records.

The two-node graph grouped triage with scheduling and calendar execution with reply recording.
The three-node graph makes it possible to see that an escalation bypasses scheduling and that a
calendar result is available before the reply is saved. Ordinary turns take one additional graph
step and still make one Claude call. Scheduling and reply delivery use the existing deterministic
services. Communication in this slice is the chat reply.

The offline demo produced identical output on the two graphs across ten turns, including two
verified bookings and recovery after a failed calendar read-back. An upgrade check against one
PostgreSQL database also resumed an English draft after the old graph had accepted one message
and rejected a subsequent one. The new graph retained the accepted history and language and
continued collecting the date for the same appointment draft.

## Reschedule a demo appointment

Open a demo patient profile in Streamlit and copy an upcoming booking’s `DEMO-…` reference from
**View appointments**. With the Google test connection restored, ask for a new date and exact start
time in the clinic timezone. For example, say “Move DEMO-… to Friday at 3 p.m.” The backend finds
the booking under that profile, checks the time, and shows the current and proposed slots. Confirm
that exact summary in a later message to move it. The feature keeps the same dentist and service,
and the new slot must be outside the current slot. A cancellation summary saved before this feature
needs to be requested again so it can bind to the appointment’s current revision.

On confirmation the backend rechecks availability and records the approved target in PostgreSQL.
It updates the original event's start and end using its Google Calendar event ID and `If-Match`
header. A fresh read must match the exact new slot before PostgreSQL switches to it. The demo
reference stays the same. In mock mode, the same flow works while the mock event is in memory.
[Google Calendar conditional modification](https://developers.google.com/workspace/calendar/api/guides/version-resources)

If the calendar result is uncertain, **View appointments** shows `rescheduling_pending` with the
last verified time. After reopening the profile, ask “Check the reschedule for DEMO-…”. This reads
the same event and records a verified move when it finds the exact target. An unresolved move
blocks further changes to that appointment and needs review if the matching event cannot be found.

### Live Google test result

On December 7, 2026, an automated Streamlit run used a disposable PostgreSQL database,
scripted Claude decisions, and Ana’s configured Google test calendar. It booked a cleaning
for December 9 at 08:00 and moved the same event to 12:00. Google showed the original slot free
and the new slot busy. The test simulated a lost first read after Google accepted the update,
so Streamlit showed `rescheduling_pending` and PostgreSQL kept the last verified time.

A fresh Streamlit session reopened the profile after a FastAPI process restart. Checking the
move verified the new time and preserved the booking reference and event ID. The run made one
create, one update, and one confirmed cancellation. Google showed the replacement slot free
after cancellation.

## Local chat observability

The API terminal emits one `chat` log entry per turn that reaches `ConversationService`. Each
entry uses `key=value` fields and includes a random `request_id` and a `conversation_ref` derived
from the backend thread key. Use the conversation reference to follow multiple turns on the same
thread. `latency_ms` covers the turn from entry to exit, including any wait for the conversation lock.

| Field | What it tells you |
| --- | --- |
| `nodes` | The LangGraph nodes actually visited, in order. An escalation goes directly from `interpret_and_triage` to `record_reply`. |
| `calendar_mode`, `storage` | The active calendar and state store. |
| `booking_action`, `booking_outcome` | The planned booking action and its recorded result. For reschedules, `reschedule_action` distinguishes a confirmation from a later status check. |
| `outcome` | `ok` for an accepted reply, `fallback` for a reply with a protected operation’s recorded status, or `error` for a failed turn. An accepted reply can report an unverified move. |
| `reason`, `provider_status` | A controlled failure category and the HTTP status when the model provider returned one. |

Entries also report model token counts and scheduling stage when available. The turn logger uses
selected metadata. Patient messages, reply text, raw thread keys, credentials, and provider error
bodies stay out of these entries. Chat tracing stays local.

## Durable workflow evaluation

Set `TEST_CONVERSATION_DATABASE_URL` to a PostgreSQL test database whose user can create
schemas. Run the English and Portuguese patient journeys with scripted Claude decisions.

```bash
uv run --offline --locked python -m scripts.eval_v3_workflow
```

Each case calls FastAPI with an isolated schema. The runner closes and opens the app lifespan
twice and keeps one simulated calendar outside those lifespans to model a persistent provider.
It checks the reply, database record, calendar event, and write counts. The cases cover resuming
a booking summary, profile isolation, a move with a lost first read-back, verifying the same
move after restart, and cancelling the appointment at its new time. Each schema is dropped
when its case finishes.

On December 7, 2026, both scripted cases passed all stages. Each journey used nine chat turns
and made one create, one move, and one cancellation. The separate live Google smoke test
above verifies the actual calendar integration.

For an opt-in interpretation run with the Claude model and credentials from `.env`, add
`--live-model`. This makes paid Claude requests and uses the same simulated calendar and
PostgreSQL checks. The December 7 evidence covers the scripted mode.

## Roadmap and release status

The [roadmap](../documents/02_FOUR_VERSION_ROADMAP.md#v3--langgraph-durable-state-and-multi-agent-orchestration)
defines three V3 learning stages. This checklist expands them into nine delivery steps.

1. [x] **Move V2 chat into LangGraph.** Add in-memory checkpoints and verify the same behavior
   with the V2 test suite and booking demo. [First slice](#first-slice)
2. [x] **Persist state in PostgreSQL.** Save conversation drafts, appointment records, and
   reply-language checkpoints. Migrate old records and verify restart recovery. [PostgreSQL](#postgresql-restart-recovery)
3. [x] **Add demo patient profiles.** Recover a profile by code, look up owned appointments,
   and verify booking and cancellation across a restart. [Demo profiles](#demo-patient-profiles)
4. [x] **Split and compare the chat graph.** Give triage, scheduling, and reply recording their
   own nodes. Check behavior parity and compatibility with saved checkpoints. [Graph design](#interaction-scheduling-and-reply)
5. [x] **Implement verified rescheduling.** Bind confirmation to the exact old and new slots,
   then move and verify the same calendar event. [Rescheduling](#reschedule-a-demo-appointment)
6. [x] **Run the live Google Calendar smoke test.** Reopen the profile after restart, verify
   the moved event, and cancel the test booking. [Live result](#live-google-test-result)
7. [x] **Add local diagnostics.** Log graph routes, booking outcomes, and safe failure categories.
   [Observability](#local-chat-observability)
8. [x] **Evaluate the full workflow and verify a fresh install.** The English and Portuguese
   cases and all 773 tests passed in a fresh Git clone with locked dependencies and PostgreSQL.
   Ruff checks passed. [Workflow evaluation](#durable-workflow-evaluation)
9. [ ] **Release V3.** The current version is `3.0.0.dev0`.
   1. Commit the evaluation and documentation, then set the package and API version to `3.0.0`
      and update the lockfile and release notes.
   2. Rerun the PostgreSQL test suite, workflow evaluation, and Ruff checks on the release code.
   3. Commit and tag `v3.0`, then verify that a fresh checkout of the tag installs and runs.
