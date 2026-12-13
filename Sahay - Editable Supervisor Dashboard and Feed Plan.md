# Sahay editable supervisor dashboard and Feed

## Decision

Keep the existing supervisor dashboard and voice console. Add supported editing workflows to the dashboard, use Supabase as the source of truth, and put a reviewable **Feed to AI** action above the hospital data views. The button publishes a numbered revision of the selected, approved changes. The voice agent reads the published facts through tools during the conversation.

A staff member can prepare several edits without affecting what the agent says. Routine actions such as check-in and taking over a call take effect when the action succeeds. A privacy withdrawal or access revocation takes effect immediately. Staff can see which changes are drafts, which are live, and which items the agent can use.

Today, the dashboard reads a Supabase supervisor snapshot and has separate endpoints for live calls, audio, and acknowledgement. The voice agent already uses Supabase tools for availability and holds, and the report model stores status and revision metadata. Add authenticated write endpoints, versioned file storage, and a publication service around these entry points. The earliest release can reuse the dashboard's existing UI and session for fictional demo data. Use named staff accounts and server-enforced permissions for real patient records. [Supervisor backend](clinic-voice-agent/agent/src/clinic_agent/supervisor.py) · [Hospital twin](sahay-hospital-twin/README.md)

## Editable surfaces and permitted actions

| Dashboard area | Staff actions | Validation and effect |
|---|---|---|
| Patient directory | Edit demographic fields, language, and verified contact information. Open the patient’s documents, appointments, and care tasks from the row. | Identity corrections use an audited workflow. Contact changes require verification before messaging or report delivery can use them. A patient merge needs designated approval and a review of linked records. |
| Patient files | Upload, label, review extracted fields, correct metadata, and replace a file by uploading a new revision. Release or withdraw through a permissions-based workflow. | Preserve the original file and versions. A wrong-patient attachment is quarantined and its grants revoked before authorized staff resolve it. |
| Doctors, departments, and services | Edit name, display details, specialty, languages, location, visit types, and consultation duration. Manage who handles services such as dressing or routine checkups. | Validate doctor and department IDs. A service maps to an approved clinician or team and eligible appointment slots. Effects on existing appointments are shown before publishing. |
| Schedule and on-call roster | Edit working hours, breaks, leave, roster shifts, slot duration, and date-specific overrides. Preview changes in a day or week view. | Show open, held, and booked slots separately. Availability checks use the published schedule. Keep times stored as absolute timestamps and display them in Asia/Kolkata. |
| Appointments and calendar | Create an authorized booking, move it to another available slot, cancel it, or correct allowed administrative fields. | Use server-side booking and rescheduling operations. Patient-impacting changes require an explicit choice and reason. The resulting notification or Calendar update is queued after the booking change commits. |
| Staff, queue, and care tasks | Assign and reassign tasks, check in patients, change queue status through valid transitions, record reasons for manual priority changes, and edit an authorized follow-up plan. | Show the current owner and operational change history. A clinician or designated supervisor approves changes to a care plan before Sahay uses it. |
| Hospital knowledge | Edit opening-hours notices, directions, service descriptions, policies, and patient preparation guides. Upload updated source documents. | Each publication has a source, owner, scope, effective date, and superseded version. Conflicting or expired sources go to review. |
| Call board, logs, analytics, and settings | Acknowledge, assign, and annotate calls. Configure approved languages, delivery templates, and policies by role. | Call events, recordings, delivery receipts, audit history, and calculated analytics remain source records. Staff add corrections or notes through separate audited actions. Credentials stay in server-side configuration. |

## From edit to published data

1. **Edit and save drafts.** Use row edit drawers for individual records, calendar controls for schedule edits, and a review screen for bulk changes. A draft saves the object ID, base version, proposed fields, author, and reason when applicable. The user can leave and resume the draft. The dashboard marks values as Draft or Live.
2. **Prepare documents asynchronously.** Uploading a file creates a draft version and an extraction job. Processing starts while staff finish their other edits. A reviewer sees the original page beside each suggested value. A successful extraction reaches Ready for review. A separate approval action makes it eligible for Feed.
3. **Review changes before feeding.** The Feed dialog shows the exact field differences, added or withdrawn files, and schedule impact. It lists held slots, booked patients, and downstream notifications or calendar changes. Staff select the ready drafts to publish. If a selected item still needs approval or conflicts with a newer record, it stays visible with its reason and the user can revise the selection.
4. **Publish one complete revision.** Use a durable publication job with a stable request key. The worker stages the approved knowledge index. When ready, a short database transaction verifies the base versions, acquires the necessary locks, applies the approved structured changes, and activates the corresponding knowledge version. It also writes the audit events and any delivery jobs. A failed publish leaves the prior revision live and gives staff a clear retry or conflict message. Repeating the same request returns the same publication result.
5. **Show the result.** Display the revision number, timestamp, actor, and per-item outcome. An **Ask AI** preview can run the same read tools against a prepared revision and show source references. Publishing refreshes the hospital-data panels independently of the live call board. Clients reload the current revision after reconnecting. [PostgreSQL locking](https://www.postgresql.org/docs/current/explicit-locking.html) · [Supabase realtime changes](https://supabase.com/docs/guides/realtime/postgres-changes)

Per-row version checking prevents two staff edits from silently overwriting each other. The second editor sees the fields that changed and can reapply their intent. Record an auditable correction with a new revision when a publication needs reversal. Revalidate appointment conflicts during reversal and retain the delivery history.

## Schedule rules around active calls

- Edit future open slots by changing schedule rules or creating a replacement slot with its own ID. Retire superseded slot IDs. A published opening-hours window and a bookable slot are separate facts. Updating a directory notice leaves appointment availability governed by the schedule.
- Preserve a booked appointment when changing roster or slot rules. If a change affects booked patients, show a conflict list and require staff to pick new eligible slots or take an explicit cancellation action. Existing patients and reminders are handled through the appointment workflow.
- Protect active holds. The existing system locks the slot during hold and confirmation. Put staff scheduling changes, transfers, holds, and confirmations under the same locking contract. Acquire locks in a documented order, keep transactions short, and recheck versions and occupancy before writing. Add an overlap constraint for active slots or an equivalent database exclusion rule to cover overlaps with different start times.
- If an edit would invalidate a live hold, surface it in review and let the hold finish or expire. An authorized urgent closure can invalidate the hold explicitly through a dedicated action that the voice agent can detect. When the caller later says yes, the confirmation tool returns the stale-slot result and Sahay naturally offers a fresh choice. Every visit still has an exact readback and fresh confirmation before booking.

## File upload, extraction, and retrieval

Use separate upload destinations for **patient files** and **hospital knowledge**. Both keep the original, file hash, type, and a version history. Patient versions carry a patient ID, document type, release status, references to an encounter or order when available, and page-level extraction sources. Hospital knowledge versions carry audience, department, language, owner, effective dates, and page or section anchors.

A backend worker checks file type and size, scans the upload, extracts text or runs OCR, then returns candidate fields with page locations. Begin with digital PDFs and a small set of scanned templates using a Python PDF parser and OCR worker. Keep the extractor behind an interface accepting a version ID and returning candidate values and page spans. The exact product meant by **CRACKL** is unresolved. Confirm its product and interface before choosing it as an extraction adapter or sending any approved data to it.

Hospital policies and public administrative material are eligible for the shared RAG index after approval. Build hybrid keyword and vector retrieval using Postgres full-text search and pgvector. Search only the active release, appropriate audience, effective date, and hospital scope. Return short evidence passages with document title, page, and revision. If sources conflict or a relevant passage is missing, Sahay offers staff help. Treat document contents as source material and keep tool permissions in the application. [Supabase hybrid search](https://supabase.com/docs/guides/ai/hybrid-search)

Patient files live in private storage with patient-scoped access. A verified report tool returns authorized metadata and the current released revision. A portal checks authorization and the release state before serving the original, including for an old notification link. Use a gated download endpoint when immediate revocation matters. Exact findings, units, dates, and instructions flow from staff-approved fields and cited originals. Interpretation or changes to clinical instructions go to the authorized clinician. [Supabase Storage access controls](https://supabase.com/docs/guides/storage/security/access-control)

## Voice behavior and exact answers

| Question or action | Source and behavior |
|---|---|
| “Is Dr. Rao available at 9:30?” | The live availability tool reads the published schedule. A hold or booking rechecks the specific option and version before final confirmation. |
| “Where do I go for dressing?” | Approved hospital knowledge supplies the location. An authorized, patient-specific care task supplies the follow-up window. |
| “Can you resend the report I lost?” | The authorized report lookup identifies the current released version and the portal delivers the stored original. |
| “Did you send the reminder?” | The delivery ledger provides the current status. A queued or provider-accepted job has its own status distinct from delivery. |

Keep LiveKit, Cartesia, the conversation reducer, and the approved speech and readback checks on their existing path. Run file processing, indexing, batch publication, and outbound notifications in background workers. The voice tool fetches only the evidence needed for that turn. A completed response keeps a consistent revision while it plays. A subsequent question reads the latest published facts. Access revocation and appointment writes always check authoritative current state. The agent keeps its conversational phrasing for greetings, clarification, and follow-up, with dates, times, names, and identifiers validated against tool results. Publishing should never require a call restart or a large prompt refresh.

## API, storage, and security boundaries

- Keep the current snapshot and live-audio APIs available. Add a staff mutation API for draft writes, authorized live actions, upload preparation, and publication jobs. Backend handlers call typed domain operations. Validate payloads, permissions, row versions, and idempotency keys at every write boundary.
- Introduce tables for draft changes, publication revisions and items, document versions, extraction jobs and provenance, knowledge chunks, access grants, notification jobs, and audit events. Retain stable patient, slot, report, and appointment IDs. Attach source versions to published fields and forecast schedule updates from rules and exceptions.
- Use named accounts with department- and role-scoped permissions for editors, scheduling supervisors, clinical release approvers, and administrators. Apply row-level access where tables or storage objects are exposed through Supabase. Keep staff write permissions distinct from voice tool permissions. Keep API keys server-side and redact patient details from operational logs. [Supabase row-level security](https://supabase.com/docs/guides/database/postgres/row-level-security)
- Queue WhatsApp, SMS, email, and Calendar actions from committed business events. Workers recheck recipient permission and current revision before delivery. Reconcile provider outcomes, avoid duplicate jobs and invitations, and expose retry or unresolved status to staff. Publishing hospital guidance changes what Sahay can answer. Patient messages are created by an applicable release or appointment event with an authorized recipient and channel.

## Rollout and acceptance

| Release | Work | Evidence to ship |
|---|---|---|
| 1 | Add staff permissions, audit, draft editing, and Feed for a doctor profile, one open schedule, and a public policy. | Dashboard diff shows before and after. A voice call in progress stays connected during publication. The next relevant question uses the new revision. |
| 2 | Add schedule rules and bulk edits, supported appointment actions, patient directory edits, and queue actions. | Simultaneous staff and voice attempts for one slot produce one winner. A held or booked slot survives ordinary schedule edits. An urgent closure triggers fresh offer handling. Two staff editors cannot overwrite each other silently. |
| 3 | Add patient uploads, extraction review, release and withdrawal, and the verified portal. | A synthetic scan with an uncertain value goes to review. The approved field matches its source page. A verified caller retrieves the exact released PDF. A different patient and an old withdrawn link are denied. |
| 4 | Connect background notifications and Calendar updates, then extend to the remaining dashboard views and approved languages. | Duplicate Feed clicks, worker restarts, and repeated provider callbacks create one effective change. A reschedule updates the same invite and replaces the reminder. Patient and staff records agree across dashboard, gateway, and voice. |

Before rollout, capture the current voice baseline and compare first-audio latency, successful booking, interruption handling, one-question intake turns, and English and Hindi recordings in staging. Load-test uploads and index builds while calls are active. A failed extraction or publication must keep the last working revision available. Rehearse database and app rollback. Launch in a demo environment first and enable each editing area separately after its tests pass.
