# V3 release decisions and verification

V3 is the local demo release for LangGraph orchestration, durable state, and verified
appointment changes. The package and OpenAPI version is `3.0.0`, and the release tag is
`v3.0`. V2 remains available at `v2.0` as the ordinary Python scheduling baseline.

## Keep one model decision per turn

LangGraph makes the handoffs between interpretation and triage, guarded scheduling, and reply
recording explicit. The direct route from triage to the reply makes escalation priority visible.
Ordinary turns use one additional graph node compared with the initial V3 graph. One Claude call
interprets each turn. Deterministic Python services handle scheduling rules and write approvals.
The two graphs produced matching output in the offline booking demo.

## Give business state its own durable record

Graph checkpoints retain the last accepted reply language. PostgreSQL conversation snapshots
retain the accepted messages and the pending workflow. Appointment rows own provider event IDs,
ownership, and booking and modification status. A local demo recovery code opens a patient profile
in a fresh chat. The same conversation ID allows a pending turn to resume across an API restart.

## Move verified appointments in place

A confirmed reschedule changes the time of the same event for the same dentist and service.
Python saves the exact approved move before calendar I/O. Google applies a conditional update
to the existing event, and a matching read-back establishes success. After an uncertain result,
a returning patient can verify that same event. The demo reference remains stable.

## Verification

- The tagged checkout installed from the frozen lockfile. All 773 tests passed with PostgreSQL
  enabled, along with Ruff lint and formatting checks.
- The API reported version `3.0.0` and the Streamlit app started. The offline mock booking demo
  and both durable workflow evaluations passed. The English and Portuguese cases used scripted
  Claude decisions to check booking approval after restart, profile isolation, rescheduling
  recovery, and cancellation. [Workflow evaluation](v3-scope.md#durable-workflow-evaluation)
- A live Streamlit test against a dedicated Google test calendar verified a move, reopened the
  profile after a FastAPI restart, and cancelled the moved event. The run used scripted Claude
  decisions and observed one calendar create, one update, and one cancellation.
  [Live Google result](v3-scope.md#live-google-test-result)

## Demo boundaries

Calendar write guards coordinate one local API process. Demo profiles use fictional data and
local recovery credentials. Mock events are process-local, and Google integration uses owned
secondary test calendars. Chat logs record routing and controlled outcomes using a derived
conversation reference. The V4 roadmap covers WhatsApp and production operations.
