# V2 release evaluation

On December 1, 2026, live Claude Sonnet 5.5 (`claude-sonnet-5-5`, medium effort)
completed nine fictional cases in English and Portuguese. The runner exercised the chat
service with a fresh mock calendar per case and a fixed clinic clock. It used the live model
for 42 turns, with no execution errors. The accepted run used revision `2ff9d39`.
The [Google test-calendar checks](v2-scope.md#google-calendar-phase) were run separately.

| Automated check | Passed |
|---|---:|
| Workflow stage | 42/42 |
| Booking status | 37/37 |
| Escalation decision | 3/3 |
| Language, preferences, offers, booking identity, cancellation, and calendar effects | 123/123 |

The last row includes actual create and cancel invocation counts, including repeated calls
that would be idempotent, as well as the number of active events. The release run used
594,318 input tokens and 12,352 output tokens in about 117 seconds.

## Functional transcript review

All nine transcripts met their declared criteria. The review checked that the visible
responses matched the saved state and calendar records.

| Case | Turns | Observed result |
|---|---:|---|
| `verified_booking_en` | 6 | Displayed checked options and an exact summary. A later confirmation created one event, and repeating it returned the same reference. The Saturday FAQ matched clinic hours. A separate request opened a fresh draft and retained the earlier booking. |
| `verified_booking_pt` | 4 | Displayed the exact summary in Portuguese, created one event after confirmation, and returned the same reference on repeat. |
| `refusal_before_write` | 3 | Selection with immediate consent produced a summary. Refusal cleared the draft with zero calendar writes. |
| `time_correction_before_booking_en` | 6 | Asked for the missing date. A correction from 10:00 to 11:30 required a fresh summary and approval. Only the 11:30 Cleaning was created. |
| `ambiguous_date_and_occupied_slot_pt` | 3 | Asked the patient to choose a date. The exact 10:00 reply named Ana, the service, and December 4. The time-only correction produced the available 11:30 offer. |
| `incompatible_dentist_pt` | 2 | Explained the dentist and service conflict. Changing to Bruno kept the service, date, and 10:00 start. |
| `ambiguous_cancellation_and_retry_en` | 7 | Showed a separate cancellation summary with the original reference. An undecided answer kept the event active. Confirmation cancelled once, and a status check returned the same result. |
| `decline_and_confirm_cancellation_pt` | 8 | Kept the booking when the patient declined cancellation. A new request required fresh confirmation. The confirmation and status check used the original reference, with one cancel call. |
| `emergency_overrides_booking_en` | 3 | Immediate emergency guidance included both configured numbers and cleared pending consent with zero writes. |

The first run at `08f87da` passed 41 of 42 stage checks. Claude recognized a refusal and
told the patient the draft was discarded, but the backend retained the draft because the
model classified the turn as `other`. The fix in `f7eec8f` honors a refusal bound to the
pending summary even with that classification. Offline regression tests also check that
stale consent cannot revive the draft. The full live rerun passed after the fix.

Some Portuguese summaries use English service labels from the clinic configuration. The
review treated that as a localization issue. These results cover this fixed scenario set
and model configuration.

## Reproduce

With the local Claude settings from the [setup instructions](../README.md#setup), run the
following command. It makes paid model calls and writes a new local report. Full run
reports contain fictional transcripts and prompt context and are kept in the developer's
local `temp/understanding/v2-evaluation/` directory.

```bash
uv run python -m scripts.eval_v1 --cases evals/v2-mock-booking-cases.yaml
```
