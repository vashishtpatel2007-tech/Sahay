import {newPickupCode, publicPickupUrl, sendReportEmail} from "./report-email.mjs";
import {makeGmailReportSender} from "./gmail-report.mjs";

const uuidPattern = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const tokenPattern = /^Bearer ([A-Za-z0-9_-]{64})$/;

class Failure extends Error {
  constructor(status, detail) {
    super(detail);
    this.status = status;
  }
}

async function digest(value) {
  const buffer = await crypto.subtle.digest("SHA-256", typeof value === "string" ? new TextEncoder().encode(value) : value);
  return Array.from(new Uint8Array(buffer), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function stableUuid(value) {
  const hash = await digest(value);
  return [hash.slice(0, 8), hash.slice(8, 12), hash.slice(12, 16), hash.slice(16, 20), hash.slice(20, 32)].join("-");
}

function isoDate(value) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
  const parsed = new Date(value + "T00:00:00Z");
  return !Number.isNaN(parsed.valueOf()) && parsed.toISOString().slice(0, 10) === value ? value : null;
}

function birthDate(value) {
  if (typeof value !== "string") return null;
  const mdy = /^(\d{1,2})[/-](\d{1,2})[/-](\d{4})$/.exec(value.trim());
  return mdy ? isoDate([mdy[3], mdy[1].padStart(2, "0"), mdy[2].padStart(2, "0")].join("-")) : isoDate(value.trim());
}

function slotNumber(code) {
  const match = /^DR-(\d{3})-(\d{8})-(\d)$/.exec(code);
  if (!match) throw new Failure(502, "Invalid hospital slot reference");
  return Number(match[2] + match[1] + match[3]);
}

function slotCode(number) {
  const match = /^(\d{8})(\d{3})(\d)$/.exec(String(number));
  if (!match) throw new Failure(404, "Unknown slot");
  return "DR-" + match[2] + "-" + match[1] + "-" + match[3];
}

function indiaTime(iso) {
  const local = new Date(Date.parse(iso) + 330 * 60_000).toISOString();
  return local.slice(0, -1) + "+05:30";
}

function appointment(visit) {
  return {
    confirmation_id: visit.appointment_code,
    provider_name: visit.doctor,
    start_time: indiaTime(visit.starts_at),
    status: visit.status,
    ...(visit.visit_kind ? { visit_kind: visit.visit_kind } : {}),
    ...(visit.slot_code ? { slot_id: slotNumber(visit.slot_code) } : {})
  };
}

const opdClock = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata", hour: "numeric", minute: "2-digit", hour12: true
});
const opdDate = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata", day: "numeric", month: "long", year: "numeric"
});
const infoTopics = ["hours", "location", "providers", "appointment_prep"];

function opdSchedule(result) {
  if (!result?.starts_at || !result.ends_at) return null;
  const from = opdClock.format(new Date(result.starts_at)).toUpperCase().replace(/\s+/g, " ");
  const until = opdClock.format(new Date(result.ends_at)).toUpperCase().replace(/\s+/g, " ");
  const day = opdDate.format(new Date(result.starts_at));
  const department = result.department ? result.department + " " : "";
  return `Published ${department}OPD appointment hours for ${day} are ${from} to ${until} IST.`;
}

function clinicInfo(directory, topic, department) {
  const hospital = directory.hospital;
  const info = {
    location: hospital.name + ", " + hospital.city + ". " +
      [...new Set(directory.doctors.map((doctor) => doctor.department + ": " + doctor.location))].join(". "),
    providers: directory.doctors
      .filter((doctor) => !department || doctor.department.toLowerCase() === department.toLowerCase())
      .map((doctor) => doctor.doctor + " — " + doctor.department).join("; "),
    appointment_prep: hospital.patient_instructions
  };
  return { topic: topic || null, content: Object.hasOwn(info, topic) ? info[topic] || null : null, topics: infoTopics };
}

function json(value, status = 200) {
  return Response.json(value, { status, headers: { "Cache-Control": "no-store" } });
}

const MAX_DOCUMENT_BYTES = 4 * 1024 * 1024;
const staffOperations = new Set(["overview", "record", "stage", "discard", "publish", "withdraw", "read_upload", "read_report"]);
const demoOperations = new Set(["demo_preferences", "demo_preference", "demo_previews", "run_demo_previews"]);
const outcomes = {
  feed_conflict: [409, "Published data or a slot changed. Refresh and review the draft."],
  invalid_staff_change: [400, "The proposed change is invalid."],
  document_unavailable: [404, "The requested document is unavailable."],
  slot_unavailable: [409, "That slot is no longer available"],
  hold_expired: [409, "That hold expired"],
  verification_required: [403, "Identity could not be verified"],
  appointment_not_found: [404, "No such appointment for this caller"],
  appointment_not_booked: [409, "That appointment can no longer be changed"],
  appointment_reset_stale: [409, "Appointments changed. Close this dialog and review the new count before deleting."],
  appointment_reset_busy: [409, "A booking or appointment email is in progress. Wait a moment and retry."],
  request_key_conflict: [409, "This action already used another request"]
};

export function makeVoiceGateway({ supabaseUrl, serverKey, fetchImpl = fetch, reportEmail = {}, gmailOAuth = null }) {
  const headers = { apikey: serverKey, "Content-Type": "application/json" };
  if (serverKey && !serverKey.startsWith("sb_secret_")) headers.Authorization = "Bearer " + serverKey;
  const pickupUrl = publicPickupUrl(reportEmail.pickupUrl);
  const gmail = makeGmailReportSender(gmailOAuth, fetchImpl);

  async function rpc(name, body = {}) {
    const url = new URL("/rest/v1/rpc/sahay_twin_" + name, supabaseUrl);
    const response = await fetchImpl(url, {
      method: "POST", headers, body: JSON.stringify(body), signal: AbortSignal.timeout(4000)
    });
    if (response.status === 204) return null;
    const payload = await response.json();
    if (response.ok) return payload;
    const mapped = outcomes[payload?.message];
    if (mapped) throw new Failure(...mapped);
    if (["22P02", "22007", "22008", "23514", "23503", "22004"].includes(payload?.code)) {
      throw new Failure(400, "The proposed data does not meet the hospital rules.");
    }
    if (["23505", "40001", "40P01"].includes(payload?.code)) {
      throw new Failure(409, "The hospital record changed. Refresh before trying again.");
    }
    throw new Failure(503, "The hospital twin could not complete the request");
  }

  async function verify(name, birth) {
    const dob = birthDate(birth);
    if (!dob || typeof name !== "string" || !name.trim() || name.length > 100) {
      throw new Failure(403, "Identity could not be verified");
    }
    const patient = await rpc("voice_patient", { p_name: name.trim(), p_birth_date: dob });
    if (!patient) throw new Failure(403, "Identity could not be verified");
    return patient;
  }

  async function staffActor(request) {
    const token = request.headers.get("X-Sahay-Staff") ?? "";
    if (!/^[0-9a-f]{64}$/.test(token)) throw new Failure(403, "Staff access required.");
    const actor = await rpc("staff_authorize", { p_digest: await digest(token) });
    if (typeof actor !== "string" || !actor) throw new Failure(403, "Staff access required.");
    return actor;
  }

  function storage(path, method, extra = {}, bucket = "sahay-patient-files") {
    const url = new URL("/storage/v1/object/" + (method === "GET" ? "authenticated/" : "") +
      bucket + "/" + path.split("/").map(encodeURIComponent).join("/"), supabaseUrl);
    return fetchImpl(url, { method, headers: { ...headers, ...extra.headers }, body: extra.body,
      signal: AbortSignal.timeout(12000) });
  }

  async function hospitalDataAnswer(question, language) {
    const matches = await rpc("find_hospital_passages", { p_query: question, p_language: language });
    const best = matches[0];
    if (!best || matches.some(row => row.hits === best.hits && row.excerpt !== best.excerpt)) {
      return { content: null, source: null };
    }
    const clean = best.excerpt.replace(/\s+/g, " ").trim();
    return {
      content: /[.!?।]$/.test(clean) ? clean : clean + ".",
      source: { code: best.code, title: best.title, version: best.version },
    };
  }

  async function processHospitalData(operation, body, actor) {
    const bucket = "sahay-hospital-data";
    const action = (payload) => rpc("staff_hospital_data", { p_operation: operation, p_body: payload, p_actor: actor });
    if (operation === "knowledge_test") {
      if (typeof body.question !== "string" || !body.question.trim() || body.question.length > 320) {
        throw new Failure(400, "Enter a hospital question up to 320 characters.");
      }
      return json(await hospitalDataAnswer(body.question, body.language ?? "en-IN"));
    }
    if (operation === "knowledge_read") {
      const file = await action({id: body.id});
      const original = await storage(file.id, "GET", {}, bucket);
      if (!original.ok) throw new Failure(503, "The original file could not be downloaded.");
      return documentResponse(original.body, file, "attachment");
    }
    if (operation === "knowledge_upload") {
      if (!["application/pdf", "image/png", "image/jpeg", "text/plain"].includes(body.mime_type) ||
          typeof body.data !== "string" || body.data.length > Math.ceil(MAX_DOCUMENT_BYTES / 3) * 4 ||
          typeof body.text !== "string" || body.text.length > 100000) {
        throw new Failure(400, "Choose a supported file up to 4 MB.");
      }
      let bytes;
      try { bytes = Uint8Array.from(atob(body.data), c => c.charCodeAt(0)); }
      catch { throw new Failure(400, "Invalid file encoding."); }
      if (!bytes.length || bytes.length > MAX_DOCUMENT_BYTES) throw new Failure(400, "Invalid file size.");
      const id = crypto.randomUUID();
      const fileName = String(body.file_name ?? "").replace(/[\x00-\x1f\x7f]/g, "").trim().slice(0, 150) || "Hospital data";
      const original = await storage(id, "POST", { body: bytes, headers: {"Content-Type": body.mime_type} }, bucket);
      if (!original.ok) throw new Failure(503, "Private storage could not accept the document.");
      try {
        return json(await action({ id, file_name: fileName, mime_type: body.mime_type, title: fileName.length > 1 ? fileName : "Hospital data",
          language: "en-IN", text: body.text.replaceAll("\0", "") }), 201);
      } catch (error) {
        if (error instanceof Failure && error.status < 500) {
          try { await storage(id, "DELETE", {}, bucket); } catch { /* Unlinked, private object. */ }
        }
        throw error;
      }
    }
    if (!["knowledge_list", "knowledge_detail", "knowledge_publish", "knowledge_unpublish"].includes(operation)) {
      throw new Failure(404, "Unknown hospital data operation.");
    }
    return json(await action(body));
  }

  async function processStaff(request, operation, body) {
    const actor = await staffActor(request);
    if (operation.startsWith("knowledge_")) return await processHospitalData(operation, body, actor);
    if (operation === "clear_appointments") {
      if (Object.keys(body).length === 0) {
        return json(await rpc("staff_clear_appointments", {p_actor: actor}));
      }
      if (body.confirmation !== "DELETE ALL" || !uuidPattern.test(body.request_id ?? "") ||
          typeof body.snapshot !== "string" || !/^[a-f0-9]{32}$/.test(body.snapshot)) {
        throw new Failure(400, "Review the appointment count and type DELETE ALL to confirm.");
      }
      return json(await rpc("staff_clear_appointments", {
        p_actor: actor, p_request: body.request_id, p_snapshot: body.snapshot,
      }));
    }
    if (operation === "book_follow_up") {
      if (body.confirmed !== true || !uuidPattern.test(body.request_id ?? "") ||
          typeof body.slot_code !== "string" || body.slot_code.length > 80) {
        throw new Failure(400, "Select a slot and confirm it with the patient.");
      }
      return json(await rpc("staff_book_follow_up", {p_patient:body.patient_code,p_slot:body.slot_code,
        p_kind:body.visit_kind,p_request:body.request_id,p_actor:actor}));
    }
    if (operation === "patient_journey" || operation === "patient_journey_save") {
      return json(await rpc("staff_patient_journey", {p_operation:operation,p_body:body,p_actor:actor}));
    }
    const appointmentEmail = (operation, payload) =>
      rpc("staff_appointment_email", {p_operation: operation, p_body: payload, p_actor: actor});
    if (operation === "appointment_email" || operation === "update_appointment_email") {
      const settings = await appointmentEmail(operation, body);
      return json({...settings, configured:Boolean(gmail)});
    }
    if (operation === "run_appointment_email") {
      if (!gmail) return json({processed:false, configured:false});
      const job = await appointmentEmail("claim_appointment_email", {});
      if (!job) return json({processed:false, configured:true});
      const result = await gmail.sendAppointment(job);
      await appointmentEmail("finish_appointment_email", {id:job.id, ...result});
      return json({processed:true, configured:true});
    }
    if (operation === "issue_report_pickup") {
      if (!/^RR-[0-9A-F]{32}$/.test(body.target ?? "") || !/^[A-Z0-9-]{3,80}$/.test(body.report ?? "") ||
          body.release_verified !== true) throw new Failure(400, "Confirm verification and select a report.");
      const code = newPickupCode();
      const result = await rpc("staff_issue_report_pickup", {p_actor: actor, p_request: body.target,
        p_report: body.report, p_digest: await digest(code)});
      return json({ code, ...result }, 201);
    }
    if (operation === "report_email" || operation === "update_report_email") {
      const changing = operation === "update_report_email";
      if (changing && (typeof body.enabled !== "boolean" || (body.enabled && body.verified !== true))) {
        throw new Failure(400, "Verify the address and the patient's permission first.");
      }
      const preferences = await rpc("staff_report_email", {p_actor: actor, p_patient: body.target,
        p_email: changing && body.enabled ? body.email : null, p_enabled: changing ? body.enabled : null});
      const demo = await rpc("gmail_demo_available", {p_patient: body.target});
      return json({...preferences, gmail_demo_available: demo, gmail_configured: Boolean(gmail),
        configured: Boolean((demo && gmail) || (reportEmail.apiKey && reportEmail.from && pickupUrl))});
    }
    if (operation === "check_report_gmail") {
      return json({configured: Boolean(gmail), connected: Boolean(gmail && await gmail.check())});
    }
    if (operation === "report_requests" || operation === "review_report_request") {
      if (operation === "review_report_request" && !/^RR-[0-9A-F]{32}$/.test(body.target ?? "")) {
        throw new Failure(400, "Invalid report request reference.");
      }
      return json(await rpc("staff_report_requests", {
        p_actor: actor, p_complete: operation === "review_report_request" ? body.target : null,
      }));
    }
    if (demoOperations.has(operation)) {
      return json(await rpc("staff_demo_notifications", { p_operation: operation, p_body: body, p_actor: actor }));
    }
    if (operation === "upload") {
      if (!/^PT-[A-Z0-9-]{2,40}$/.test(body.patient_code ?? "") ||
          !["application/pdf", "image/png", "image/jpeg"].includes(body.mime_type) ||
          typeof body.data !== "string" || body.data.length > Math.ceil(MAX_DOCUMENT_BYTES / 3) * 4) {
        throw new Failure(400, "Choose a PDF, PNG, or JPEG up to 4 MB.");
      }
      let bytes;
      try { bytes = Uint8Array.from(atob(body.data), c => c.charCodeAt(0)); }
      catch { throw new Failure(400, "Invalid file encoding."); }
      if (!bytes.length || bytes.length > MAX_DOCUMENT_BYTES) throw new Failure(400, "Invalid file size.");
      const id = crypto.randomUUID();
      const path = body.patient_code + "/" + id;
      const saved = await storage(path, "POST", { body: bytes, headers: {"Content-Type": body.mime_type} });
      if (!saved.ok) throw new Failure(503, "Private storage could not accept the document.");
      const checksum = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)),
        byte => byte.toString(16).padStart(2, "0")).join("");
      try {
        return json(await rpc("staff_action", { p_operation: operation, p_actor: actor, p_body: {
          id, patient_code: body.patient_code, mime_type: body.mime_type, object_path: path, file_hash: checksum,
          file_name: String(body.file_name || "Report").replace(/[\x00-\x1f\x7f]/g, "").slice(0, 150),
          fields: body.fields && typeof body.fields === "object" ? body.fields : {},
        }}), 201);
      } catch (error) {
        // Keep the object if the DB response is ambiguous. It has no released reference.
        if (error instanceof Failure && error.status < 500) {
          try { await storage(path, "DELETE"); } catch { /* private unlinked object */ }
        }
        throw error;
      }
    }
    if (!staffOperations.has(operation)) throw new Failure(404, "Unknown staff operation.");
    const result = await rpc("staff_action", { p_operation: operation, p_body: body, p_actor: actor });
    if (operation === "record" && body.entity === "patient") {
      const uploads = await rpc("staff_pending_uploads", { p_patient: body.target, p_actor: actor });
      return json({ ...result, uploads });
    }
    if (!["read_upload", "read_report"].includes(operation)) return json(result);
    const source = await storage(result.object_path, "GET");
    if (!source.ok) throw new Failure(503, "The private document could not be opened.");
    return documentResponse(source.body, result, "inline");
  }

  function documentResponse(body, file, disposition) {
    return new Response(body, { headers: {
      "Content-Type": file.mime_type,
      "Content-Disposition": disposition + "; filename*=UTF-8''" + encodeURIComponent(file.file_name).replace(/'/g, "%27"),
      "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    }});
  }

  async function redeemPickup(rawCode) {
    const code = typeof rawCode === "string" ? rawCode.trim().toLowerCase() : "";
    if (!/^[a-f0-9]{40}$/.test(code)) throw new Failure(404, "The requested document is unavailable.");
    const p_digest = await digest(code);
    const file = await rpc("report_pickup", {p_digest, p_consume: false});
    const source = await storage(file.object_path, "GET");
    if (!source.ok) throw new Failure(503, "The private document could not be opened.");
    const bytes = await source.arrayBuffer();
    await rpc("report_pickup", {p_digest, p_consume: true});
    return documentResponse(bytes, file, "attachment");
  }

  async function requestReport(body) {
    if (!["blood", "lab", "report"].includes(body.category)) throw new Failure(400, "Invalid report category.");
    const patient = await verify(body.name, body.date_of_birth);
    const request = await rpc("voice_request_report", {p_patient: patient.patient_code, p_category: body.category});
    if (body.email_requested !== true) return request;
    const review = {...request, email_status: "review"};
    try {
      if (gmail) {
        const demo = await rpc("gmail_demo_claim", {p_request: request.reference});
        if (demo.email_status === "attach") return await sendGmailDemo(request, demo);
        if (demo.email_status !== "not_demo") return {...request, email_status: demo.email_status};
      }
      if (!reportEmail.apiKey || !reportEmail.from || !pickupUrl) return review;
      const code = newPickupCode();
      const digestValue = await digest(code);
      const claim = await rpc("report_email_claim", {p_request: request.reference, p_digest: digestValue});
      if (claim.email_status !== "send") return {...request, email_status: claim.email_status};
      const result = await sendReportEmail({apiKey: reportEmail.apiKey, from: reportEmail.from, pickupUrl: pickupUrl.href,
        recipient: claim.destination, code, requestKey: `sahay-report/${digestValue}`, fetchImpl});
      await rpc("report_email_finish", {p_digest: digestValue, p_state: result.state, p_receipt: result.receipt ?? null});
      return result.state === "accepted" ? {...request, email_status: "accepted"} : review;
    } catch {
      // The request already exists. Preserve the staff handoff if a mail outcome is uncertain.
      return review;
    }
  }

  async function sendGmailDemo(request, claim) {
    let result = {state:"rejected"};
    try {
      const [source, connected] = await Promise.all([
        storage(claim.object_path,"GET"), gmail.check(),
      ]);
      if (connected && source.ok) {
        const bytes = new Uint8Array(await source.arrayBuffer());
        if (bytes.length>=5 && bytes.length<=1024*1024 &&
            new TextDecoder().decode(bytes.subarray(0,5))==="%PDF-" && await digest(bytes)===claim.file_hash) {
          result = await gmail.sendPdf({recipient:claim.destination,attachment:bytes,jobId:claim.job_id});
        }
      }
    } catch {
      // Storage and OAuth must succeed before any provider send is attempted.
    }
    await rpc("gmail_demo_finish", {p_job:claim.job_id,p_state:result.state,p_receipt:result.receipt ?? null});
    return {...request, email_status:result.state==="accepted" ? "attachment_accepted" : "review"};
  }

  return async function handle(request) {
    try {
      const url = new URL(request.url);
      const path = url.pathname.split("/").filter(Boolean).at(-1);
      if (path === "public-report-download") {
        if (!pickupUrl || request.headers.get("Origin") !== pickupUrl.origin || request.method !== "POST" ||
            !request.headers.get("Content-Type")?.startsWith("application/x-www-form-urlencoded")) {
          throw new Failure(404, "The requested document is unavailable.");
        }
        const raw = await request.text();
        if (raw.length > 128) throw new Failure(404, "The requested document is unavailable.");
        return await redeemPickup(new URLSearchParams(raw).get("code"));
      }
      const credential = tokenPattern.exec(request.headers.get("Authorization") ?? "")?.[1];
      if (!credential) throw new Failure(401, "Missing or invalid voice credential");
      if (!supabaseUrl || !serverKey) throw new Failure(503, "The hospital twin is unavailable");
      if (!(await rpc("voice_authorize", { p_digest: await digest(credential) }))) {
        throw new Failure(401, "Missing or invalid voice credential");
      }
      const query = url.searchParams;
      const callId = request.headers.get("X-Call-Id") ?? "";
      if (request.method === "GET") {
        if (path === "clinic-info") {
          const topic = query.get("topic");
          const department = query.get("department");
          if (department && department.length > 120) throw new Failure(400, "Invalid department");
          if (topic === "knowledge") {
            const matches = await rpc("search_knowledge", { p_query: query.get("question") ?? "",
              p_language: query.get("language") ?? "en-IN" });
            const first = matches[0];
            const answer = first?.voice_answer?.trim();
            // An exact approved answer is spoken only when all matching entries agree.
            const content = answer && matches.every(row => row.voice_answer?.trim() === answer) ? answer : null;
            if (content) return json({ topic, content, source: { code: first.code, title: first.title, version: first.version } });
            if (matches.some(row => row.voice_answer?.trim())) return json({ topic, content: null, source: null });
            return json({ topic, ...await hospitalDataAnswer(query.get("question") ?? "", query.get("language") ?? "en-IN") });
          }
          if (topic === "hours") {
            const day = query.get("date");
            if (day && !isoDate(day)) throw new Failure(400, "Invalid date");
            const schedule = await rpc("voice_opd_hours", { p_day: day, p_department: department });
            return json({ topic, content: opdSchedule(schedule), topics: infoTopics });
          }
          return json(clinicInfo(await rpc("directory"), topic, department));
        }
        if (["health", "clinic"].includes(path)) {
          const directory = await rpc("directory");
          return json({
            status: "ok", clinic: directory.hospital.name, database: "sahay_twin",
            slug: "sahay-demo", name: directory.hospital.name, timezone: directory.hospital.timezone
          });
        }
        if (path === "supervisor-snapshot") {
          const day = query.get("date");
          if (day && !isoDate(day)) throw new Failure(400, "Invalid date");
          return json(await rpc("supervisor_snapshot", { p_day: day }));
        }
        if (path === "caller-memory") {
          return json({ known: false, upcoming_appointments: 0 });
        }
        if (path === "availability") {
          const day = query.get("date");
          const doctor = query.get("provider_id");
          const department = query.get("department");
          if ((day && !isoDate(day)) || (doctor && !/^\d{3}$/.test(doctor))) {
            throw new Failure(400, "Invalid date or provider");
          }
          const result = await rpc("availability", {
            p_day: day, p_doctor: doctor ? "DR-" + doctor : null, p_department: department?.slice(0, 120) ?? null, p_limit: 16
          });
          return json({ slots: result.slots.map((item) => ({
            slot_id: slotNumber(item.slot_code), provider_id: Number(item.doctor_code.slice(3)),
            provider_name: item.doctor, specialty: item.department,
            reason_category: query.get("reason") ?? "checkup", start_time: indiaTime(item.starts_at)
          })) });
        }
      }
      if (request.method === "POST") {
        let body;
        try {
          body = await request.json();
        } catch {
          throw new Failure(400, "Invalid JSON body");
        }
        if (!body || typeof body !== "object" || Array.isArray(body)) throw new Failure(400, "Invalid JSON body");
        if (path.startsWith("staff-")) return await processStaff(request, path.slice(6), body);
        if (path === "knowledge-search") {
          if (typeof body.query !== "string" || !body.query.trim()) throw new Failure(400, "A knowledge question is required.");
          return json({ matches: await rpc("search_knowledge", { p_query: body.query, p_language: body.language ?? "en-IN" }) });
        }
        if (path === "patient-journey") {
          const patient = await verify(body.name, body.date_of_birth);
          return json(await rpc("voice_journey", { p_patient: patient.patient_code }));
        }
        if (path === "report-requests") {
          return json(await requestReport(body), 201);
        }
        if (path === "report-pickup") {
          return await redeemPickup(body.code);
        }
        if (path === "supervisor-call") {
          await rpc("supervisor_record", {
            p_call_id: body.call_id, p_revision: body.revision, p_phase: body.phase, p_priority: body.priority,
            p_intent: body.intent, p_summary_code: body.summary_code,
            p_started_at: body.started_at, p_updated_at: body.updated_at, p_ended_at: body.ended_at,
            p_acknowledged: body.acknowledged
          });
          return json({ ok: true });
        }
        if (path === "hold-slot") {
          const code = slotCode(body.slot_id);
          const clientKey = request.headers.get("Idempotency-Key");
          const stable = clientKey ? await stableUuid(callId + "/hold/" + code + "/" + clientKey) : crypto.randomUUID();
          const held = await rpc("voice_hold", { p_slot: code, p_request: stable });
          return json({ slot_id: body.slot_id, hold_id: held.hold_id, expires_at: held.expires_at });
        }
        if (path === "confirm-booking") {
          const dob = birthDate(body.date_of_birth);
          if (!dob || typeof body.patient_name !== "string" || !body.patient_name.trim() || body.patient_name.length > 100) {
            throw new Failure(403, "Identity could not be verified");
          }
          if (!uuidPattern.test(body.hold_id)) throw new Failure(409, "That hold expired");
          const reason = typeof body.reason === "string" ? body.reason : "";
          const kind = /\bdressing follow[ -]?up\b/i.test(reason) ? "dressing_follow_up" :
            /\bfollow[ -]?up\b/i.test(reason) ? "follow_up" : null;
          const booked = await rpc("voice_book_visit", {p_hold:body.hold_id,p_name:body.patient_name,p_birth_date:dob,
            p_new_patient:body.new_patient===true,p_visit_kind:kind});
          return json({ ...appointment(booked), patient_name: booked.patient_name });
        }
        if (path === "call-metrics") {
          await rpc("voice_metrics", {
            p_call_id: body.call_id, p_mode: body.mode, p_outcome: body.outcome,
            p_turns: Array.isArray(body.turns) ? body.turns.length : body.turns,
            p_tool_total: body.tool_total, p_tool_success: body.tool_success
          });
          return json({ ok: true });
        }
        if (["verify-identity", "appointments", "resend-confirmation", "reschedule", "cancel", "staff-tasks"].includes(path)) {
          const patient = await verify(body.name, body.date_of_birth);
          if (path === "verify-identity") return json({ verified: true, name: patient.name });
          if (path === "appointments") {
            const upcoming = await rpc("voice_upcoming_appointments", {p_patient:patient.patient_code});
            return json({ appointments: upcoming.map(appointment) });
          }
          if (path === "resend-confirmation") {
            if (!/^[A-Z0-9-]{3,32}$/.test(body.confirmation_id ?? "")) {
              throw new Failure(404, "No upcoming appointment for this caller");
            }
            if (!gmail) return json({status:"unavailable"});
            const key = request.headers.get("Idempotency-Key");
            const requestId = key ? await stableUuid(callId+"/confirmation/"+body.confirmation_id+"/"+key) : crypto.randomUUID();
            return json(await rpc("voice_resend_confirmation", {p_patient:patient.patient_code,
              p_appointment:body.confirmation_id,p_request:requestId}));
          }
          if (path === "staff-tasks") {
            throw new Failure(501, "Refill requests need to go to hospital staff");
          }
          if (!/^[A-Z0-9-]{3,32}$/.test(body.confirmation_id)) throw new Failure(404, "No such appointment for this caller");
          const code = path === "reschedule" ? slotCode(body.new_slot_id) : null;
          const key = request.headers.get("Idempotency-Key");
          const operation = key ? await stableUuid(callId+"/"+path+"/"+key) : crypto.randomUUID();
          const updated = await rpc("voice_change", {
            p_patient: patient.patient_code, p_appointment: body.confirmation_id,
            p_action: path, p_request: operation, p_slot: code
          });
          return json(path === "cancel" ? {
            confirmation_id: updated.appointment_code, status: updated.status
          } : appointment(updated));
        }
      }
      throw new Failure(404, "Unknown hospital endpoint");
    } catch (error) {
      if (error instanceof Failure) return json({ detail: error.message }, error.status);
      return json({ detail: "The hospital twin is unavailable" }, 503);
    }
  };
}
