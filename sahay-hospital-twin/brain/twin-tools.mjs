const string = (description) => ({ type: "string", description });
const date = { ...string("Clinic-local calendar date as YYYY-MM-DD."), format: "date" };
const department = {
  type: "string",
  enum: ["GEN", "CARD", "ORTH", "PAED"],
  description: "Department code from find_doctors."
};
const slot = string("Slot code previously returned by find_available_slots.");
const appointment = string("Appointment code previously returned by get_my_hospital_status.");
const version = {
  type: "integer",
  minimum: 1,
  description: "Version returned for the current appointment."
};

const specs = {
  find_doctors: {
    description: "Find doctors, spoken languages, departments and OPD locations.",
    properties: { department, language: string("BCP 47 language tag such as kn-IN.") }
  },
  find_available_slots: {
    description: "Find currently available visit times. Availability can change before booking.",
    properties: { day: date, department, doctor: string("Doctor code from find_doctors.") }
  },
  get_my_hospital_status: {
    description: "Read the verified patient's visits, OPD queue, report readiness or waitlist.",
    properties: {
      section: { type: "string", enum: ["visits", "queue", "reports", "waitlist"] }
    },
    required: ["section"]
  },
  book_visit: {
    description: "Book a slot after an exact read-back and the patient's fresh confirmation.",
    properties: { slot },
    required: ["slot"]
  },
  reschedule_visit: {
    description: "Move the current visit after the patient confirms the new slot.",
    properties: { appointment, version, slot },
    required: ["appointment", "version", "slot"]
  },
  cancel_visit: {
    description: "Cancel the specific visit after the patient confirms it.",
    properties: { appointment, version },
    required: ["appointment", "version"]
  },
  check_in: {
    description: "Check the verified patient in for today's visit after confirmation.",
    properties: { appointment, version },
    required: ["appointment", "version"]
  },
  join_waitlist: {
    description: "Join a department waitlist for the date confirmed by the patient.",
    properties: { department, day: date },
    required: ["department", "day"]
  }
};

const mutations = {
  book_visit: "book",
  reschedule_visit: "reschedule",
  cancel_visit: "cancel",
  check_in: "check_in",
  join_waitlist: "join_waitlist"
};

const businessErrors = new Set([
  "verification_required", "report_verification_required", "readback_and_confirmation_required",
  "invalid_action", "request_key_conflict", "appointment_not_found", "appointment_changed",
  "appointment_not_booked", "slot_required", "slot_unavailable", "same_day_check_in_only",
  "invalid_waitlist_preference"
]);

export const toolDefinitions = Object.entries(specs).map(([name, spec]) => ({
  type: "function",
  function: {
    name,
    description: spec.description,
    parameters: {
      type: "object",
      properties: spec.properties,
      required: spec.required ?? [],
      additionalProperties: false
    }
  }
}));

function matchesSchema(args, spec) {
  if (!args || typeof args !== "object" || Array.isArray(args)) return false;
  if (spec.required?.some((key) => !Object.hasOwn(args, key))) return false;

  return Object.entries(args).every(([key, value]) => {
    if (!Object.hasOwn(spec.properties, key)) return false;
    const rule = spec.properties[key];
    if (rule.enum) return rule.enum.includes(value);
    if (rule.type === "integer") return Number.isSafeInteger(value) && value >= rule.minimum;
    if (typeof value !== "string" || value.length === 0 || value.length > 80) return false;
    if (rule.format !== "date") return true;
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
    const parsed = new Date(value + "T00:00:00Z");
    return !Number.isNaN(parsed.valueOf()) && parsed.toISOString().slice(0, 10) === value;
  });
}

function matchesConfirmation(confirmed, name, args, patientCode) {
  return confirmed?.tool === name && confirmed.patientCode === patientCode &&
    typeof confirmed.requestId === "string" &&
    /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(confirmed.requestId) &&
    confirmed.arguments && Object.keys(confirmed.arguments).length === Object.keys(args).length &&
    Object.entries(args).every(([key, value]) => confirmed.arguments[key] === value);
}

function failure(error) {
  return { ok: false, error };
}

export function makeTwinToolHandler({ supabaseUrl, serverKey, fetchImpl = fetch }) {
  const base = new URL(supabaseUrl);
  if (base.protocol !== "https:" || !serverKey || serverKey.startsWith("sb_publishable_")) {
    throw new Error("Configure an HTTPS Supabase URL and a server credential.");
  }

  const headers = { apikey: serverKey, "Content-Type": "application/json" };
  if (!serverKey.startsWith("sb_secret_")) headers.Authorization = "Bearer " + serverKey;

  async function rpc(fn, body, uncertainWrite = false) {
    try {
      const response = await fetchImpl(new URL("/rest/v1/rpc/sahay_twin_" + fn, base), {
        method: "POST",
        headers,
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(5000)
      });
      const payload = await response.json();
      if (response.ok) return { ok: true, data: payload };
      if (businessErrors.has(payload?.message)) return failure(payload.message);
    } catch {
      // A transport timeout does not tell us whether a write committed.
    }
    return failure(uncertainWrite ? "outcome_unknown" : "twin_unavailable");
  }

  // session belongs to the trusted voice host. Keep it outside the model's tool arguments.
  return async function handleTool(name, args = {}, session = {}) {
    const spec = Object.hasOwn(specs, name) && specs[name];
    if (!spec || !matchesSchema(args, spec)) return failure("invalid_tool_arguments");

    if (name === "find_doctors") {
      return rpc("directory", { p_department: args.department, p_language: args.language });
    }
    if (name === "find_available_slots") {
      return rpc("availability", { p_day: args.day, p_department: args.department, p_doctor: args.doctor });
    }

    const patientCode = session.verifiedPatientCode;
    if (!patientCode) return failure("verification_required");

    if (name === "get_my_hospital_status") {
      const reportAccess = session.reportAccess === true;
      if (args.section === "reports" && !reportAccess) return failure("report_verification_required");
      return rpc("patient_summary", {
        p_verified_patient: patientCode,
        p_section: args.section,
        p_report_access: reportAccess
      });
    }

    const confirmation = session.confirmation;
    if (!matchesConfirmation(confirmation, name, args, patientCode)) {
      return failure("readback_and_confirmation_required");
    }

    return rpc("visit_action", {
      p_verified_patient: patientCode,
      p_request_id: confirmation.requestId,
      p_action: mutations[name],
      p_confirmed: true,
      p_slot: args.slot,
      p_appointment: args.appointment,
      p_expected_version: args.version,
      p_department: args.department,
      p_preferred_on: args.day
    }, true);
  };
}
