# AI interview integration

The candidate page is `/ai-interview/$token`. HR uses `/dashboard/recruitment/ai-interview`. The frontend client is `src/services/aiInterviewBotApi.ts` in `aurix-ai-for`. API examples below are relative to the API origin. JSON success responses contain a `data` field. Recording playback returns binary data.

## HR routes

Use the signed-in HR client with tenant admin access. All paths in this table start with `/api/v1/ai-interview`.

| Request | Input and behavior |
| --- | --- |
| POST /invite | Send `{"application_id":"<uuid>","interview_type":"VIDEO"}` or choose `TEXT`. A 201 response contains `session_id`, `invite_url`, `email_sent` and `questions_count`. If delivery fails, show the private link once for copying. A duplicate active invite returns 409. |
| GET /results | Optional `job_id`, `status`, `search`, `page` and `limit`. Pages start at 1. Limit is 1–100. Search matches the applicant name or job title. Filtered counts are returned in `total`. |
| GET /results/{sid} | Review the transcript, cited answer excerpts, scores, recordings, request for a human and prior decision. A null score requires manual review. |
| POST /results/{sid}/decision | Send `{"action":"SHORTLIST","reason":"..." }` or `REJECT` after HR review. Only completed sessions can receive a decision. |
| POST /results/{sid}/revoke | Close an open invitation, including an expired session still marked scheduled or in progress internally. |
| GET /recordings/{clip_id} | Fetch an authenticated WebM blob. Revoke the object URL when the viewer closes. |

The status filter accepts `SCHEDULED`, `IN_PROGRESS`, `COMPLETED`, `HUMAN_REQUESTED`, `CANCELLED` and `EXPIRED`. Expiry is calculated when reading open invitations. It does not rewrite closed sessions.

## Candidate routes

Use a separate client without HR authorization. Every path below starts with `/api/v1/ai-interview/sessions/{token}`. Treat the link as a private credential. Exclude it from analytics, proxy logs, referrers and error telemetry.

| Request | Behavior |
| --- | --- |
| GET | Load the current state and show any existing completion or human request before starting. |
| POST /device-check | Video only. Send `has_camera`, `has_microphone`, `camera_test_passed` and `microphone_test_passed` as booleans after real device checks. |
| POST /consent | Send `{"consent_given":true}` after agreement. For video this follows the device check. |
| POST /start | Start or resume a written interview. Read `current_question`. |
| POST /answer | Send `{"question_id":"<uuid>","answer_text":"..."}` with up to 12,000 characters. The server advances and automatically completes the final turn. After a lost response or 409, reload state before attempting another submission. |
| POST /complete | Returns the already completed state. Cannot skip unanswered questions. |
| POST /request-human | Optional `reason` of up to 750 characters. Stops the AI session. |

## Video connection

Use `wss://<api-host>/api/v2/interview-ws/session/{token}` over HTTPS. The browser origin must match `INTERVIEW_FRONTEND_URL` or the configured frontend base origin. After `ready` send `{"type":"start"}` or `{"type":"reconnect"}`. Render `session_started.current_question`. Optional audio follows in `question_audio`.

1. Record a WebM with video and microphone audio. Keep each clip within 24 MiB and 180 seconds.
2. Send `{"type":"answer_begin","question_id":"<uuid>"}`. On the matching `answer_ready`, send binary chunks of at most 256 KiB and then `{"type":"answer_end"}`.
3. Wait for `transcription_final` and `answer_saved`. Keep the recording in memory until the server confirms progress. After reconnecting, retry only if the current question still matches. Release devices on exit.
4. Handle `session_completed`, `audio_error` and `error`. Offer a human interviewer when device support or permission is unavailable.

## Release verification

- Build the UI with `VITE_API_URL` pointing to the same environment as the invitation service. Allow the exact frontend origin for HTTP and WebSocket connections. Configure the proxy for WebSocket upgrades and inference latency. The frontend allows 180 seconds for invitations and 150 seconds for candidate HTTP calls.
- Run `npm run test -- src/pages/CandidateAIInterviewPage.test.tsx src/services/aiInterviewBotApi.test.ts`, `npm run typecheck` and `npm run build` in the frontend. Run `python -m pytest tests/test_ai_interview_readiness.py -q` and `python scripts/verify_ai_interview.py --model --video` in the backend.
- On staging, check migrations, Redis, API readiness, worker and Beat. Test a real browser using a synthetic candidate and a controlled inbox. Confirm protected playback across a container restart, then expire a test clip and check the scheduled cleanup. Verify the private volume is shared with the worker and the speech model is mounted read-only.
- Compare scores with independent human ratings across representative roles and languages. Keep every hiring decision with HR. Monitor manual reviews, inference timeouts, invitation delivery and storage usage under expected load.
