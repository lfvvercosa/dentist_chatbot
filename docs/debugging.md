# Follow a conversation in the debugger

Use Streamlit as the patient and VS Code to pause the FastAPI backend. A paused request stays
pending in Streamlit; continuing execution delivers the reply to the same conversation.

The local `.vscode/launch.json` includes **Dentist: guided conversation (API + Streamlit)**.
Select it in Run and Debug and press F5. It starts the API on `127.0.0.1:8001` without reload
and Streamlit on `127.0.0.1:8501`, pointed at that API. Wait for API startup to complete,
then open http://127.0.0.1:8501. This profile calls live Claude with the configured model and
credentials. It sets the model's network timeout to 300 seconds and disables retries.

Streamlit sends chat requests with `timeout=None` so they can wait at breakpoints.
The model call has its own network timeout.

The VS Code profiles are local ignored files. To use an existing API debug session on port
8001 and start just its frontend in a terminal:

```bash
CHAT_API_URL=http://127.0.0.1:8001 \
  uv run streamlit run frontend/streamlit_app.py --server.port 8501
```

Keep the API process running between messages and use the same Streamlit tab/conversation id.
By default, state and backend history are in memory and an API restart discards them.
The [PostgreSQL setup](v3-scope.md#postgresql-restart-recovery) preserves them across restarts.
The normal `uvicorn --reload` command restarts the API when code changes; leave reload off for this session.
The compound's Stop button stops both processes. Pausing and continuing preserves their memory.

## First message

In `app/services/conversation.py`, click the gutter to add breakpoints in the graph nodes.
`handle_message` obtains the conversation lock before invoking the graph. Concurrent turns for
the same conversation wait until the current turn completes.

| Statement | What is available when paused there |
|---|---|
| `now = self._current_time()` in `_interpret_and_triage` | `turn.user_message`, the loaded `state` including prior history, and the log's `turn.log.request_id` |
| `outcome = self._workflow.process(state, result, graph_state["now"])` in `_handle_scheduling` | The validated model reply and structured proposals in `result`, before Python applies scheduling decisions |
| `return {"reply": outcome.reply, "language": result.language}` in `_record_reply` | Final `outcome.reply`, accepted state, and the saved user and assistant messages |

Send **“Quero marcar uma consulta”** in Streamlit. It should stay on “Thinking...” while paused.
At the first breakpoint, inspect `turn.user_message` and `state.messages`. Use F10 (Step Over) to run one
line at a time: capture the clock, build the prompt, then make the model call. That model call
needs to finish before `result` becomes available.

At the workflow call, inspect `result.intent`, `result.service_update`, and `result.text`.
Use F11 (Step Into) to enter the workflow, or F10 to execute it and inspect the returned outcome.
Shift+F11 steps out of the current function. F5 continues to the next enabled breakpoint.
These are VS Code's default debugger shortcuts; the toolbar has the same controls.

For this first message, we expect a consultation preference and a backend question about the
next missing detail. Actual extraction depends on the live model. The first node routes escalation
guidance straight to `_record_reply`. The scheduling node validates proposals for other turns.

At the return in `_record_reply`, inspect:

```python
outcome.reply  # exact text about to be returned to Streamlit
state.messages[-1]  # the same assistant reply saved in backend history
state.service_id
state.stage
```

`result.text` is the model's proposed prose. `outcome.reply` is the actual answer: the backend
may replace model prose with a missing-detail question, checked offer, selection summary, or
configured guidance. Press F5 so the HTTP response completes and Streamlit displays it.

Continue with one message at a time. The Streamlit sidebar id should match `conversation_id`;
the next request's `state.messages` should contain the previous successful exchange. Share the
highlighted statement and the relevant proposal/stage when asking for help with the next step.

## Where to step next

| Function | Responsibility to observe |
|---|---|
| `_interpret_and_triage` | One model call and direct routing of escalation guidance |
| `SchedulingWorkflow.process` | FAQ and scheduling outcomes |
| `PreferenceResolver.resolve` | Detached preference changes, validation, and completeness |
| `AvailabilityService.find_slots` | Exact candidates calculated through the mock calendar |
| `resolve_slot_selection` | Lookup of a saved option without another calendar read |
| `resolve_confirmation` | Match consent to the pre-turn proposal ID, exact future slot, and stage |
| `_apply_state` | Apply successful draft fields before history; retain independent operation bookkeeping |
| `BookingTurnService.complete` | Run the authorized action and choose the actual backend outcome reply |
| `BookingService.execute` | Dentist lock, operation registration, exact recheck, create once, and verify |
| `verify_booking_operation` | Read back the saved operation and compare exact active event details |

The mock is the active calendar. Chat can create in-memory demo events; it makes no Google
calls. Variable inspection shows replies without adding patient text to application logs.

After selecting an option, inspect `state.booking_proposal` and `state.stage` at the final
breakpoint. The proposal holds the selected slot and its server-generated summary ID; the
stage is `awaiting_confirmation`. In the following request, `result.confirmation_update` can
refer to that ID. A matching clear approval moves internally to `ready_to_book`; then
`BookingTurnService.complete` calls guarded creation/read-back. Place a breakpoint on
`execution = self._booking.execute(state)` to observe this boundary. On verified success,
the final stage is `booked`, the reply contains a demo reference, and the editable draft is
cleared. Repeated booking turns return the retained result without another create. Changing
preferences before approval clears the proposal; a new selection creates a new ID. "No" to
the summary or explicit whole-request abandonment clears the draft without cancelling an event.
Restart the no-reload API after loading this code.

`state.booking_operation` is separate from that editable draft. Inspect it before calendar
I/O and after verification: it retains the operation UUID, exact proposal, status, and any
known event ID. A failed read-back enters `booking_unknown`; later booking/status turns only
retrieve that original operation. A stale occupied slot produces fresh offers requiring a
new selection/confirmation. The offline `scripts.try_chat_booking` demo forces verification
failure and recovers with the same reference and no extra write.

To start another appointment after verified success, explicitly ask for a separate booking.
Inspect `result.booking_request_update`: action=new must reference the current verified
operation UUID. `outcome.start_new_booking` triggers archival to `state.completed_bookings`
after new preferences validate. It starts a new draft without approving anything in that turn.
Unknown results cannot take this transition. Earlier events remain intact.

If a later model/decision fails while a protected operation exists, the service returns its
recorded status without accepting the latest message into history or making new calendar
calls. Break on `interpretation_failure_reply` to inspect that fallback. With no protected
operation, unusable model output still follows the HTTP 503 path below. Live model interpretation
is separate from the offline tests; the app still makes one model call per incoming message.

VS Code documents the [Python debugger](https://code.visualstudio.com/docs/python/debugging)
and [compound launch configurations](https://code.visualstudio.com/docs/debugtest/debugging-configuration#_compound-launch-configurations).

## If Streamlit shows HTTP 503

The failed request has finished. Variables appear again when a later request pauses at a
breakpoint. Select the API terminal (the launch command contains `uvicorn`, port 8001) and find
the `chat` warning containing `outcome=error`. The `nodes` and `reason` fields show where and why
the turn failed. For a model-provider HTTP failure, `provider_status` gives the original status.
[Local chat observability](v3-scope.md#local-chat-observability)

To inspect a future provider HTTP failure, place a breakpoint on `raise LLMError(...)` inside
the `except anthropic.APIStatusError as exc` branch in app/llm/claude.py. While paused there,
evaluate `exc.status_code` in Debug Console.

A live request exposed a 400 saying the integer schema's `minimum` property was unsupported.
The Claude adapter now uses `anthropic.transform_schema(AssistantDecision)` for the outgoing
schema, as recommended in the [structured-output docs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs#using-a-raw-json-schema).
Full Pydantic validation still rejects zero/negative option numbers and malformed proposals.
The fix changes schema preparation, not the patient's message or the debugger timeout.

After changing backend code during this no-reload session, stop and start the guided profile
again to load the fix, then retry the message. The API restart clears in-memory conversations.
