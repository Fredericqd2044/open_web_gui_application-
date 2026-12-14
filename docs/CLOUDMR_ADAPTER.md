# CloudMR Brain adapter

This adapter runs inside Open WebUI's existing FastAPI server. It connects authenticated
Open WebUI users to the existing CloudMR Brain API; it creates no AWS resources and
requires no AWS IAM credentials. Brain remains responsible for authorization, validation,
approval verification, quota checks and actual compute dispatch.

```text
Browser -> /api/v1/cloudmr/* on local Open WebUI -> shared Brain API -> AgentCore/tools
```

## What this change implements

- Brain account linking, expiry/status and unlinking, scoped to the verified Open WebUI user.
- Structured chat forwarding with page context: message, sessionId, setup/revision,
  selected file IDs, computing unit and backend-issued repair/proposal IDs.
- Existing Brain file catalogue, computing-unit selection data, and job/status reads.
- Explicit approval generation through Brain. Signatures stay in server memory; the
  browser receives an opaque, short-lived approvalRef bound to the exact context and chat.
- Submission, correction and resubmission approval injection in the correct Brain field.
- Single-use approval references and no automatic HTTP retries, including on uncertain submits.
- The complete Brain response (actions, data, citations and toolCalls), not just reply text.
- Typed browser API functions in `src/lib/apis/cloudmr/index.ts`.

The existing CloudMR experiment panels are STILL preview components. This change does
not silently connect the normal OpenAI chat-completions route, add a model provider,
implement file uploads/download resolution, or make placeholder buttons operational.
The next UI change must call the new client and apply the returned structured actions.
Open WebUI chat attachments are not Brain scientific input files.

## Local configuration

Use Node 22 and Python 3.11 or 3.12, within this repository's declared ranges. The adapter
uses FastAPI/Pydantic/HTTPX already declared in the backend requirements; no new runtime
dependency is added.

1. Copy the settings in `cloudmr/adapter.env.example` into your ignored local `.env`,
   replacing the API ID with the shared Brain endpoint. Keep Open WebUI authentication enabled.
2. Export those variables in the shells starting the servers. The Vite proxy and Python
   server must share the same backend URL. Never put Brain credentials in a `VITE_*` variable.
3. After installing the project's normal backend/frontend dependencies, run the Python
   server with one worker (from the repository root):

   ```bash
   PYTHONPATH=backend uvicorn open_webui.main:app --host 127.0.0.1 --port 8080 --workers 1
   ```

4. In a second shell, run `npm run dev -- --host 127.0.0.1 --port 5173` and sign into
   Open WebUI. The CloudMR linking UI still needs wiring; use the API client below for integration.

Normal `npm run dev` proxies `/api` to Open WebUI. Do NOT change WEBUI_BACKEND_URL to
Brain: Open WebUI's own authentication, chat database and API format are different.
No Ollama model is required by this adapter. Brain runs the actual agent/model.

The custom `cloudmr/vite.hmr.config.ts` describes an older mock/container setup; it does
not launch or configure this real adapter automatically.

## Endpoints

All paths below begin with `/api/v1/cloudmr`. Every route requires the normal Open WebUI
Bearer token via `get_verified_user`; it never accepts a browser-provided Brain JWT/userId.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/connection` | configured/linked status and expiry |
| POST | `/connection` | `{email,password}`: link to Brain; no token returned |
| DELETE | `/connection` | remove link and all pending approvals |
| POST | `/chat` | `{message,sessionId,context,approvalRef?}` -> structured AgentResponse |
| POST | `/approvals` | explicit user approval -> opaque approvalRef |
| GET | `/files?app=camrie` | Brain file IDs/filenames; also supports mroptimum |
| GET | `/computing-units?app=camrie` | safe unit metadata; endpoints/keys/roles removed |
| GET | `/jobs` | current Brain user's jobs |
| GET | `/jobs/{uuid}` | current Brain user's job details/status |

```ts
import { linkBrainAccount, chatWithBrain } from '$lib/apis/cloudmr';

// OWUI token is the signed-in Open WebUI session token. Do not persist password.
await linkBrainAccount(openWebUIToken, emailInput, passwordInput);
const response = await chatWithBrain(openWebUIToken, {
  message: 'List my recent jobs. Do not submit computation.',
  sessionId: chatId,
  context: { appId: 'central', page: 'jobs', setup: {} }
});
// Render response.message AND process response.actions/data/citations/toolCalls.
```

## Approval flow

1. Ask Brain to validate/stage the experiment without approval. Display its exact
   `approve_submission` request or correction proposal and proposed changes.
2. Only after the user clicks Approve, call `approveBrainAction` with `action`, `sessionId`,
   the current `context`, and the exact setup being approved. The adapter derives Brain
   identity from the linked account and includes selected file IDs in the signed binding.
3. Send `chatWithBrain` with the SAME context and sessionId plus the returned approvalRef.
   The adapter adds submissionApproval, correctionApproval or resubmissionApproval server-side.
4. Clear the reference after this request, account change or any context/setup change.
   Never save approvalRef to the chat record. After network uncertainty, check jobs before
   making a fresh approval or attempting submission again.

For corrections, `setup` in the approval request is the proposed correctedSetup, but
`context.setup` remains the original setup and carries correctionProposalId/workflowId.
For resubmission, `setup` is the exact approvalSetup returned by the resubmission plan;
context contains its plan/source IDs. Brain rechecks these bindings before acting.
An approval does not itself submit a computation.

## Required follow-up when wiring the preview UI

- Build PageContext from real selected Brain file IDs and settings; do not validate an empty
  page and assume the model can infer the setup from the user's sentence.
- Keep stable sessionId for a chat and separate backend-issued repair IDs per app. The
  client-generated workflowInstanceId is NOT an existing Brain workflowId. Omit workflowId
  on a new request and store Brain's returned ID; clear old app bindings during handoff.
- Existing preview persistence limits configuration depth to four, which can strip nested
  MRO file descriptors. Do not send that truncated preview state as an execution snapshot.
- Track computingUnitId and distinguish validation `needs_review` from passed/failed.
- Apply `apply_setup` actions to the correct app, increment/use the returned revision,
  clear old approvals, and revalidate after changes. Do not auto-approve convention flags.
- Implement actual buttons, polling and downloads using recorded Brain job IDs. The adapter
  does not execute returned UI actions on its own or enforce a fixed tool sequence.

## Tests and current verification

```bash
PYTHONPATH=backend python -m pytest backend/tests/test_cloudmr_adapter.py -q
ruff check --no-cache backend/open_webui/utils/cloudmr_adapter.py \
  backend/open_webui/routers/cloudmr.py backend/tests/test_cloudmr_adapter.py
```

Tests use HTTPX MockTransport; route tests replace only Open WebUI's database-backed auth
with a test dependency. They do not run AWS jobs or initialize the full Open WebUI database.
A read-only service check against the shared Brain verified linking, catalogue, units,
jobs, a successful list_user_jobs agent call, structured responses and unlinking.
See `cloudmr/adapter-verification.json`. No production code was deployed to AWS.
Full Open WebUI startup/build and browser-panel integration have not been verified here.

## MVP deployment boundary

Account links and pending signatures are in process memory only. Passwords and refresh
tokens are discarded; token expiry or server restart requires relinking. Set
UVICORN_WORKERS=1; the adapter refuses configured multi-worker mode. Before publishing
multiple workers/instances, replace the session store with a protected shared store
and implement token refresh/relink UX. Replacing a link invalidates pending approvals.
Adapter request/response bodies are excluded from Open WebUI audit body capture, and
validation errors do not echo rejected credentials. No secrets belong in Git or chat state.
