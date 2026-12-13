import {installFeed} from "./feed.js";
const $ = (selector) => document.querySelector(selector);
const workspace = $("#workspace");
const shell = $("#shell");
const search = $("#global-search");
const dialog = $("#call-detail");
const T = "/supervisor/api";
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({
  "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"
}[c]));
const icon = (name) => '<svg aria-hidden="true"><use href="#i-' + name + '"/></svg>';
const TZ = "Asia/Kolkata";
const dateFmt = new Intl.DateTimeFormat("en-IN", { timeZone: TZ, weekday: "short", day: "numeric", month: "short" });
const clockFmt = new Intl.DateTimeFormat("en-IN", { timeZone: TZ, hour: "2-digit", minute: "2-digit" });
const isoFmt = new Intl.DateTimeFormat("en-CA", { timeZone: TZ, year: "numeric", month: "2-digit", day: "2-digit" });

const views = {
  live: ["Live Call Monitor","Dashboard"], handoffs: ["Active Handoffs","Dashboard"],
  appointments: ["Daily Bookings","Appointments"], calendar: ["Appointment Calendar","Appointments"],
  schedule: ["Doctor’s Schedule","Doctor’s Schedule"], oncall: ["On-call Registry","Doctor’s Schedule"],
  logs: ["Call Logs","Monitoring"], patients: ["Patient Directory","Directory"],
  queue: ["Staff & Queue Manager","Operations"], analytics: ["AI Performance","Operations"],
  "hospital-data": ["Hospital Data","Operations"], knowledge: ["Hospital Knowledge","Operations"], settings: ["Settings & Audio","Operations"],
  "report-requests": ["Report Requests","Operations"]
};
const phases = {
  incoming:"Incoming", listening:"AI listening", thinking:"AI working", ai_speaking:"AI speaking",
  waiting_for_staff:"Waiting for staff", staff_connected:"Supervisor connected", ended:"Ended"
};
const intents = {
  unknown:"Intent pending", schedule_appointment:"Appointment booking", reschedule_appointment:"Reschedule request",
  cancel_appointment:"Cancellation request", hours_location:"Hospital information", insurance_verification:"Insurance enquiry",
  speak_to_human:"Staff requested", medication_refill:"Refill enquiry", clinical_question:"Clinical enquiry",
  test_results:"Report enquiry", billing_question:"Billing enquiry", emergency:"Emergency flag"
};
const summaries = {
  connecting:"The caller is connecting.", greeting:"The assistant is greeting the caller.",
  working:"The assistant is processing the request.", availability_checked:"Availability has been checked in the hospital twin.",
  slot_held:"A slot is reserved temporarily. Awaiting confirmation.",
  booking_confirmed:"The appointment was confirmed in the hospital twin.",
  identity_checked:"The caller passed patient verification.", appointments_checked:"Upcoming appointments were looked up.",
  appointment_moved:"The appointment was moved.", appointment_cancelled:"The appointment was cancelled.",
  clinic_info_checked:"The assistant retrieved hospital information.",
  booking_confirmation_requested:"The patient requested a booking confirmation.",
  report_request_queued:"The caller's report-copy request was queued for the front desk.",
  tool_needs_retry:"The last hospital action could not be completed. The assistant can retry or ask for staff.",
  emergency_detected:"The voice worker detected emergency language. The caller may need immediate staff assistance.",
  staff_requested:"A staff handoff was requested. Review the call or take over."
};
const languages = { "en-IN":"English", "hi-IN":"Hindi", "kn-IN":"Kannada", "mr-IN":"Marathi", "ml-IN":"Malayalam", "gu-IN":"Gujarati", "ta-IN":"Tamil" };
const barHeights = [8,6,13,10,17,29,14,19,11,5,9,15,8,22,28,16,7,14,10,18,8,5,11,15,9,5];
const wave = '<div class="wave" aria-hidden="true">' + barHeights.map((height, index) =>
  '<i style="--h:' + height + 'px;--delay:-' + (index % 7 * .09).toFixed(2) + 's"></i>').join("") + '</div>';

let hospital = null;
let date = "";
let liveRows = [];
let liveSocket;
let refreshTimer;
let reconnectTimer;
let liveReady = false;
let signedIn = false;
let detailId = null;
let filter = "all";
let department = "";
let doctor = "";
let layout = localStorage.getItem("sahay-layout") === "list" ? "list" : "grid";
let alerts = localStorage.getItem("sahay-alerts") === "true";
let stateGeneration = 0;
let reportRequests = null;
let reportRefresh = 0;
let reportLoadFailed = false;
let toastTimer;
let alertContext;
const feed = installFeed({api,esc,displayName,getHospital:()=>hospital,refreshHospital,refreshHospitalData,refreshReportRequests,toast});

function isoDay(value = new Date()) {
  const parts = Object.fromEntries(isoFmt.formatToParts(new Date(value)).map(({type,value}) => [type,value]));
  return [parts.year, parts.month, parts.day].join("-");
}
function offsetDay(day, offset = 0) {
  const value = new Date(day + "T12:00:00+05:30");
  value.setUTCDate(value.getUTCDate() + offset);
  return isoDay(value);
}
function shortDay(day) { return dateFmt.format(new Date(day + "T12:00:00+05:30")); }
function time(iso) { return iso ? clockFmt.format(new Date(iso)) : "—"; }
function when(iso) { return iso ? dateFmt.format(new Date(iso)) + " · " + time(iso) : "—"; }
function seconds(row) {
  return Math.max(0, Math.floor(((row.ended_at ? Date.parse(row.ended_at) : Date.now()) - Date.parse(row.started_at)) / 1000));
}
function duration(row) {
  const s = seconds(row);
  return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
}
function id(row) { return "Call " + row.call_id.slice(-8).replace(/Z$/, ""); }
function patientReference(row) {
  const matches = hospital?.patients.filter((p)=>p.display_name===row.patient_name) ?? [];
  return matches.length===1 ? matches[0].code : null;
}
function displayName(name) {
  const labels = hospital?.latin_names;
  return labels && Object.hasOwn(labels,name) ? labels[name] : name;
}
function view() { const key = location.hash.slice(1); return Object.hasOwn(views, key) ? key : "live"; }
function matches(...values) {
  const query = search.value.trim().toLowerCase();
  return !query || values.some((value) => [value,displayName(value)]
    .some((label) => String(label ?? "").toLowerCase().includes(query)));
}
function activeCalls() {
  return liveRows.filter((row) => !row.ended_at)
    .sort((a,b) => b.priority - a.priority || Number(a.acknowledged) - Number(b.acknowledged) ||
      a.started_at.localeCompare(b.started_at));
}
function allCalls() {
  const rows = new Map((hospital?.calls ?? []).map((row) => [row.call_id,row]));
  liveRows.forEach((row) => rows.set(row.call_id,row));
  return [...rows.values()].sort((a,b) => b.started_at.localeCompare(a.started_at));
}
function rowById(key) { return liveRows.find((r) => r.call_id === key) ?? allCalls().find((r) => r.call_id === key); }
function isLive(row) { return liveReady && !!row && liveRows.some((r) => r.call_id === row.call_id && !r.ended_at); }
function callStatus(row) { return row.ended_at ? "Ended" : isLive(row) ? phases[row.phase] : "Signal lost"; }
function badge(text, style = "") { return '<span class="badge ' + style + '">' + esc(text) + '</span>'; }
function callBadge(row) {
  return row.priority === 2 ? badge("Emergency","danger") : row.priority ? badge("Handoff","attention") :
    badge(callStatus(row), row.phase === "ai_speaking" && isLive(row) ? "online" : "");
}
function words(text) { return String(text ?? "—").replaceAll("_"," ").replace(/^./,(s) => s.toUpperCase()); }
function lang(tag) { return languages[tag] ?? tag; }
function iconBadge(label, name, style) {
  return '<span class="badge ' + style + '">' + icon(name) + esc(label) + '</span>';
}
function action(text, name, actionName, key, variant = "") {
  return '<button class="button ' + variant + '" data-action="' + actionName + '" data-id="' + esc(key) + '">' +
    (name ? icon(name) : "") + esc(text) + '</button>';
}
function panelHeader(title, note, extra = "") {
  return '<header class="panel-heading"><div><h2>' + esc(title) + '</h2>' +
    (note ? '<p>' + esc(note) + '</p>' : "") + '</div><div class="panel-actions">' + extra + '</div></header>';
}
function empty(title, note, name, extra = "") {
  return '<div class="empty"><span class="empty-icon">' + icon(name) + '</span><h3>' + esc(title) +
    '</h3><p>' + esc(note) + '</p>' + extra + '</div>';
}
function toast(text, critical = false) {
  const node = $("#toast");
  node.textContent = text;
  node.classList.toggle("alert",critical);
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.hidden = true, 5000);
}

function notifyCall(row, critical = false) {
  toast("",critical);
  $("#toast").innerHTML = '<div class="toast-call"><strong>' +
    esc((critical ? "Emergency alert · " : "Incoming call · ") + id(row)) +
    '</strong><p>' + esc(summaries[row.summary_code] ?? "A caller has connected.") +
    '</p><div class="panel-actions">' + action("View call","","detail",row.call_id) +
    action("Listen live","headphones","listen",row.call_id) + '</div></div>';
}

async function api(path, options) {
  const response = await fetch(T + path, { cache:"no-store", ...options });
  if (!response.ok) {
    const raw = await response.text();
    let message = raw;
    try { message = JSON.parse(raw).detail ?? raw; } catch { /* plain text error */ }
    const error = new Error(message);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

function feedStatus(ready) {
  const label = $("#feed-status");
  label.className = "badge " + (ready ? "online" : "offline");
  label.innerHTML = '<i></i>' + (ready ? "Live monitoring" : "Reconnecting");
}
function bindLive() {
  if (!signedIn) return;
  clearTimeout(reconnectTimer);
  const protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(protocol + "//" + location.host + T + "/live");
  liveSocket = socket;
  socket.onmessage = (event) => {
    const message = JSON.parse(event.data);
    if (socket !== liveSocket || message.type !== "calls") return;
    const wasReady = liveReady;
    const prior = new Map(liveRows.map((row) => [row.call_id,row]));
    liveRows = message.calls;
    liveReady = true;
    feedStatus(true);
    if (wasReady) {
      const raised = activeCalls().find((row) => row.priority === 2 && (prior.get(row.call_id)?.priority ?? 0) < 2);
      const incoming = activeCalls().find((row) => !prior.has(row.call_id));
      if (raised) { notifyCall(raised,true); playAlert(); }
      else if (incoming) notifyCall(incoming);
      const scheduleChanged = liveRows.some(row =>
        ["booking_confirmed","appointment_moved","appointment_cancelled"].includes(row.summary_code) &&
        prior.get(row.call_id)?.summary_code !== row.summary_code);
      if (scheduleChanged) {
        void feed.refreshPatientVisits();
        if (["appointments","calendar","schedule","patients"].includes(view())) void refreshHospital();
      }
    }
    drawMetrics();
    if (["live","handoffs","logs"].includes(view())) drawWorkspace();
    if (detailId && dialog.open) drawDetail();
  };
  socket.onclose = () => {
    if (socket !== liveSocket) return;
    liveReady = false;
    feedStatus(false);
    drawMetrics();
    if (["live","handoffs","logs"].includes(view())) drawWorkspace();
    if (signedIn) reconnectTimer = setTimeout(bindLive, 1200);
  };
}

async function refreshHospitalData() {
  await feed.reloadHospitalData();
  if (signedIn && view()==="hospital-data") drawWorkspace();
}

async function refreshHospital(renewSession = true) {
  const generation = ++stateGeneration;
  const banner = $("#offline-banner");
  try {
    const value = await api("/hospital" + (date ? "?date=" + encodeURIComponent(date) : ""));
    if (generation !== stateGeneration) return;
    hospital = value;
    date ||= hospital.day;
    $("#hospital-name").textContent = hospital.directory.hospital.name;
    $("#db-status").textContent = "Supabase connected";
    banner.hidden = true;
    if (!signedIn) { unlock(); void feed.reload().then(()=>{if(view()==="knowledge")drawWorkspace();}); }
    drawMetrics();
    drawWorkspace();
    if(view()==="hospital-data") void refreshHospitalData();
  } catch (error) {
    if (generation !== stateGeneration) return;
    if (error.status === 401 && renewSession) {
      try {
        await api("/session", {method:"POST"});
        if (generation === stateGeneration) await refreshHospital(false);
        return;
      } catch {
        // Show the connection error below if this workstation session could not be renewed.
      }
    }
    $("#db-status").textContent = "Supabase unavailable";
    banner.textContent = "Hospital data is temporarily unavailable. Live call controls use the local voice connection.";
    banner.hidden = false;
  }
}

async function refreshReportRequests(target) {
  const revision=++reportRefresh;
  try {
    const result=target ? await api("/edit/review_report_request",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({target})}) : await api("/edit/report_requests");
    if(!signedIn || revision!==reportRefresh) return;
    reportRequests=result.requests;
    reportLoadFailed=false;
  } catch(error) {
    if(revision!==reportRefresh || !signedIn) return;
    if(target) throw error;
    reportLoadFailed=true;
  }
  if(view()==="report-requests") drawWorkspace();
}

function unlock() {
  if (signedIn) return;
  signedIn = true;
  bindLive();
  refreshTimer = setInterval(()=>{
    void refreshHospital();
    if(view()==="report-requests") void refreshReportRequests();
  }, 15000);
  render();
  if(view()==="report-requests") void refreshReportRequests();
}
function kpi(label, value, caption, pictogram, style, href) {
  return '<div class="kpi ' + style + '"><a href="#' + href + '"><span class="kpi-title">' + label +
    '</span><strong>' + esc(value) + '</strong><small>' + esc(caption) +
    '</small><span class="symbol">' + icon(pictogram) + '</span></a></div>';
}
function drawMetrics() {
  const active = activeCalls();
  const handoffs = active.filter((row) => row.priority);
  const critical = handoffs.filter((row) => row.priority === 2 && !row.acknowledged).length;
  const speaking = active.filter((row) => row.phase === "ai_speaking").length;
  const incoming = active.filter((row) => row.phase === "incoming").length;
  $("#bell-dot").hidden = !critical;
  $("#sidebar-alerts").hidden = !handoffs.length;
  $("#sidebar-alerts").textContent = handoffs.length;
  $("#kpis").innerHTML = [
    kpi("Active calls", liveReady ? active.length : "—", speaking + " AI speaking", "pulse", "success", "live"),
    kpi("Handoff alerts", liveReady ? handoffs.length : "—", critical ? critical + " emergency awaiting review" : "Live escalation queue", "warning", "hot", "handoffs"),
    kpi("Connecting now", liveReady ? incoming : "—", "Browser voice sessions", "phone", "", "live"),
    kpi("AI bookings today", hospital?.outcomes.booked ?? "—", "Confirmed calls · IST", "calendar", "success", "analytics")
  ].join("");
}
function callCard(row) {
  const tone = row.priority === 2 ? "emergency" : row.priority ? "attention" : row.phase === "ai_speaking" ? "talking" :
    row.phase === "staff_connected" ? "staff" : "";
  const title = row.priority === 2 ? "Emergency · staff assistance" : row.priority ? "Handoff required" : callStatus(row);
  return '<article class="call-card ' + tone + '" data-call="' + esc(row.call_id) +
    '"><header class="call-band">' + (row.priority ? icon("warning") : '<span class="phase-dot"></span>') + esc(title) +
    '<span class="right" data-duration="' + esc(row.call_id) + '">' + duration(row) + '</span></header><div class="call-body">' +
    '<div class="call-main"><div><button data-action="detail" data-id="' + esc(row.call_id) + '">' + esc(id(row)) + '</button><span>' +
    esc([row.patient_name_latin ?? displayName(row.patient_name),patientReference(row),intents[row.intent] ?? words(row.intent)].filter(Boolean).join(" · ")) +
    '</span></div><small>' + (row.acknowledged ? "Reviewed" : esc(callStatus(row))) + '</small></div>' +
    '<div class="summary"><strong>Live summary</strong>' + esc(summaries[row.summary_code] ?? "Call activity is being updated.") + '</div>' +
    wave + '<div class="card-actions">' + action("Listen live","headphones","listen",row.call_id) +
    action("Take over","mic","takeover",row.call_id,row.priority === 2 ? "critical" : "primary") + '</div></div></article>';
}
function renderBoard(key) {
  const active = activeCalls();
  const buckets = {
    all:active, handoff:active.filter((r)=>r.priority),
    speaking:active.filter((r)=>r.phase==="ai_speaking"), incoming:active.filter((r)=>r.phase==="incoming")
  };
  const labels = {all:"All calls",handoff:"Needs handoff",speaking:"AI speaking",incoming:"Incoming"};
  const selected = key === "handoffs" ? "handoff" : filter;
  const rows = buckets[selected].filter((r) => matches(id(r),r.call_id,r.patient_name,r.patient_name_latin,intents[r.intent],callStatus(r),summaries[r.summary_code]));
  const tabs = Object.entries(labels).map(([value,label]) => '<button role="tab" aria-selected="' + (value === selected) +
    '" data-action="filter" data-id="' + value + '">' + label + ' <span>' + buckets[value].length + '</span></button>').join("");
  const display = ["grid","list"].map((value)=>'<button aria-label="' + words(value) + ' view" aria-pressed="' + (layout===value) +
    '" data-action="layout" data-id="' + value + '">' + icon(value) + words(value) + '</button>').join("");
  const controls = '<div class="toolstrip"><div class="tabs" role="tablist" aria-label="Call filters">' + tabs +
    '</div><div class="panel-actions">' + action(alerts ? "Mute alert sound" : "Enable alert sound", alerts ? "volume" : "mute", "sound", "") +
    '<div class="segmented" aria-label="Call layout">' + display + '</div></div></div>';
  const head = panelHeader(key === "handoffs" ? "Calls requiring staff" : "Live Call Board",
    "Emergencies appear first. Speaking status follows audio playback.", badge(liveReady ? "Live" : "Offline",liveReady ? "online" : "offline"));
  if (!rows.length) {
    const note = !liveReady ? "The console is reconnecting to the voice worker." :
      selected === "handoff" ? "Escalated calls will appear here as they happen." :
      active.length ? "Change the filter or search to see other live calls." :
      "Start a call in the patient console to follow the conversation here.";
    return head + controls + empty(!liveReady ? "Live feed paused" : active.length || selected === "handoff" ?
      "No matching calls" : "No active calls", note,"headphones",
      !active.length && liveReady && selected === "all" ? '<a href="/" target="_blank" rel="noopener" class="button">Open patient console</a>' : "");
  }
  if (layout === "list") return head + controls + table(["Call","Status","Live summary","Duration","Actions"],rows.map((r)=>[
    action(id(r),"","detail",r.call_id),callBadge(r),esc(summaries[r.summary_code]),'<span data-duration="' + esc(r.call_id) + '">' +
    duration(r) + '</span>', action("Listen live","headphones","listen",r.call_id) + " " +
    action("Take over","mic","takeover",r.call_id,r.priority === 2 ? "critical" : "")
  ]));
  return head + controls + '<div class="calls">' + rows.map(callCard).join("") + '</div>';
}
function table(headers, rows) {
  if (!rows.length) return empty("No matching records","Change the filters or select a different day.","list");
  return '<div class="table-wrap"><table><thead><tr>' + headers.map((h)=>'<th scope="col">' + esc(h) + '</th>').join("") +
    '</tr></thead><tbody>' + rows.map((row)=>'<tr>' + row.map((cell)=>'<td>' + cell + '</td>').join("") + '</tr>').join("") +
    '</tbody></table></div>';
}
function pickedDates() {
  return '<input class="date-input" type="date" data-input="day" aria-label="Hospital date" value="' + esc(date || isoDay()) + '">' +
    action("Today","calendar","today","");
}
function selects(pairs, value, name, label) {
  return '<select class="filter" data-input="' + name + '" aria-label="' + esc(label) + '"><option value="">' + esc(label) +
    '</option>' + pairs.map(([key,text])=>'<option value="' + esc(key) + '"' + (value===key ? " selected" : "") +
    '>' + esc(text) + '</option>').join("") + '</select>';
}
function status(value) {
  return badge(words(value),["booked","checked_in","available"].includes(value) ? "online" :
    ["held","waiting"].includes(value) ? "attention" : value === "cancelled" ? "danger" : "");
}
function renderData(key) {
  if(key==="report-requests") {
    const head=panelHeader("Report copy requests","Requests taken by the voice receptionist",action("Refresh","pulse","refresh-reports",""));
    if(reportLoadFailed) return head+empty("Report requests unavailable","Use Refresh to retry.","shield");
    if(!reportRequests) return head+'<p role="status">Loading requests…</p>';
    const categories={blood:"Blood report",lab:"Lab report",report:"Report copy"};
    const emailStatus={accepted:"Accepted by mail provider",rejected:"Email rejected",unconfirmed:"Email unconfirmed",sending:"Email requested"};
    return head+table(["Patient","Request","Received (IST)","Status","Email","Actions"],reportRequests.filter(r=>
      matches(r.display_name,r.patient_code,categories[r.category],r.reviewed_at ? "Reviewed" : "Awaiting review")).map(r=>[
        esc(displayName(r.display_name))+'<small>'+esc(r.patient_code)+'</small>',esc(categories[r.category]),esc(when(r.requested_at)),
        badge(r.reviewed_at ? "Reviewed" : "Awaiting review",r.reviewed_at ? "online" : "attention"),
        esc(emailStatus[r.email_status]||"—"),
        feed.editButton("patient",r.patient_code,"Open patient")+feed.pickupButton(r.reference,r.patient_code)+
          (r.reviewed_at ? "" : action("Mark reviewed","","review-report",r.reference))
      ]));
  }
  if (key==="hospital-data") return panelHeader("Hospital Data","Source files and published answers for Sahay")+feed.hospitalData();
  if (!hospital && key !== "settings") {
    return panelHeader(views[key][0],"Hospital Twin · Supabase",action("Refresh","pulse","refresh","")) +
      empty("Hospital data unavailable","Use Refresh to retry the connection.","shield");
  }
  const doctors = hospital?.directory.doctors ?? [];
  const depts = [...new Set(doctors.map((d)=>d.department))].sort().map((d)=>[d,d]);
  const dep = selects(depts,department,"department","All departments");
  if (key==="knowledge") return panelHeader("Hospital knowledge","Approved guidance for patient questions")+feed.knowledge();
  if (key === "appointments" || key === "calendar") {
    const rows = hospital.visits.filter((v)=>(!department || v.department===department) &&
      matches(v.code,v.patient,v.patient_code,v.doctor,v.department,v.status));
    const head = panelHeader(key==="appointments" ? "Bookings by day" : "Seven-day appointment calendar",
      "Hospital appointments · India Standard Time",pickedDates() + dep +
      (key==="appointments" ? action("Delete all appointments","","clear-appointments","","critical") : ""));
    if (key === "appointments") return head + table(["Time","Patient","Doctor","Department","Reference","Status","Actions"],
      rows.filter((r)=>isoDay(r.starts_at)===date).map((r)=>[
        esc(time(r.starts_at)),esc(displayName(r.patient))+'<small>'+esc(r.patient_code)+'</small>',esc(displayName(r.doctor)),
        esc(r.department)+(r.visit_kind ? '<small>'+esc(r.visit_kind==="dressing_follow_up" ? "Dressing follow-up" : "Follow-up")+'</small>' : ''),
        esc(r.code),status(r.status),feed.editButton("appointment",r.code,"Manage")
      ]));
    return head + '<div class="calendar-grid">' + Array.from({length:7},(_,index)=>{
      const day = offsetDay(date,index);
      const booked = rows.filter((r)=>isoDay(r.starts_at)===day);
      return '<div class="calendar-day"><strong>' + esc(shortDay(day)) + '</strong>' +
        (booked.length ? booked.map((r)=>feed.editButton("appointment",r.code,time(r.starts_at)+" · "+displayName(r.patient))).join("") : '<small>No visits</small>') + '</div>';
    }).join("") + '</div>';
  }
  if (key === "schedule") {
    const selectable = doctors.filter((d)=>!department || d.department===department);
    const rows = hospital.schedule.filter((r)=>(!department || r.department===department) && (!doctor || r.doctor_code===doctor) &&
      matches(r.doctor,r.department,r.location,r.appointment_code,r.status));
    return panelHeader("OPD appointment slots","Open, held and booked slots from the hospital schedule",
      pickedDates() + dep + selects(selectable.map((d)=>[d.doctor_code,displayName(d.doctor)]),doctor,"doctor","All doctors")) +
      table(["Time","Doctor","Department","Location","Status","Appointment","Actions"],rows.map((r)=>[
        esc(time(r.starts_at)+"–"+time(r.ends_at)),esc(displayName(r.doctor)),esc(r.department),esc(r.location),status(r.status),esc(r.appointment_code ?? "—"),feed.editButton("slot",r.slot_code)
      ])) + '<div class="secondary-panel">' + panelHeader("Doctor directory","Departments and supported languages") +
      table(["Doctor","Department","Languages","OPD location","Actions"],selectable.filter((d)=>matches(d.doctor,d.department,...d.languages)).map((d)=>[
        esc(displayName(d.doctor)),esc(d.department),esc(d.languages.map(lang).join(", ")),esc(d.location),feed.editButton("doctor",d.doctor_code)
      ])) + '</div><div class="secondary-panel">'+panelHeader("Departments","Locations and department names")+
       table(["Department","Location","Actions"],(hospital.directory.departments||[]).map(d=>[
         esc(d.name),esc(d.location),feed.editButton("department",d.code)
       ]))+'</div>';
  }
  if (key === "oncall") return panelHeader("On-call contacts","Synthetic hospital roster · Internal extension directory",dep) +
    table(["Department","Clinician","Coverage (IST)","Extension","Actions"],hospital.on_call.filter((r)=>(!department || r.department===department) &&
      matches(r.department,r.doctor,r.extension)).map((r)=>[
        esc(r.department),esc(displayName(r.doctor)),esc(r.start_local.slice(0,5)+"–"+r.end_local.slice(0,5)),esc(r.extension),feed.editButton("oncall",r.department_code)
    ]));
  if (key === "patients") return panelHeader("Patient directory","Fictional patients in the Hospital Twin") +
    table(["Patient ID","Name","Preferred language","Upcoming visits","Released reports","Actions"],hospital.patients.filter((r)=>
      matches(r.code,r.display_name,lang(r.preferred_language))).map((r)=>[
        esc(r.code),esc(displayName(r.display_name)),esc(lang(r.preferred_language)),esc(r.upcoming_visits),esc(r.released_reports),feed.editButton("patient",r.code,"Open patient")
    ]));
  if (key === "queue") return panelHeader("OPD check-in queue","Today’s positions by doctor · " + shortDay(hospital.today)) +
    table(["Position","Patient","Doctor","Checked in"],hospital.queue.filter((r)=>matches(r.patient,r.patient_code,r.doctor)).map((r)=>[
      esc("#"+r.position),esc(displayName(r.patient))+"<small>"+esc(r.patient_code)+"</small>",esc(displayName(r.doctor)),esc(time(r.checked_in_at))
    ])) + '<div class="secondary-panel">' + panelHeader("Appointment waitlist","Requests waiting for a suitable slot") +
    table(["Reference","Patient","Department","Preferred day","Status","Actions"],hospital.waitlist.filter((r)=>matches(r.code,r.patient,r.department)).map((r)=>[
      esc(r.code),esc(displayName(r.patient)),esc(r.department),esc(shortDay(r.preferred_on)),status(r.status),feed.editButton("waitlist",r.code)
    ])) + '</div>';
  if (key === "logs") return panelHeader("Recent calls","Operational summaries and timing") +
    table(["Call","Started (IST)","Intent","Priority / status","Summary","Duration"],allCalls().filter((r)=>
      matches(id(r),r.call_id,intents[r.intent],callStatus(r),summaries[r.summary_code])).map((r)=>[
      action(id(r),"","detail",r.call_id),esc(when(r.started_at)),esc(intents[r.intent] ?? words(r.intent)),callBadge(r),
      esc(summaries[r.summary_code] ?? "—"),'<span data-duration="' + esc(r.call_id) + '">' + duration(r) + '</span>'
    ]));
  if (key === "analytics") {
    const m = hospital.outcomes;
    return panelHeader("Voice outcomes today","Completed metrics received since midnight IST") +
      table(["Metric","Value"],[
        ["Call summaries received",esc(m.total)],["Booked",esc(m.booked)],["Escalated",esc(m.escalated)],
        ["Abandoned",esc(m.abandoned)],["Tool calls succeeded",esc(m.tool_success) + " of " + esc(m.tool_total)],
        ["Tool success rate",m.tool_total ? esc(Math.round(100*m.tool_success/m.tool_total))+"%" : "—"]
      ]);
  }
  return panelHeader("Workstation preferences","Audio controls and access") +
    '<div class="setting-list"><div class="setting-row"><div><strong>Emergency alert sound</strong><small>Play a short tone when a new emergency is detected.</small></div>' +
    action(alerts ? "Disable sound" : "Enable sound",alerts ? "volume":"mute","sound","") +
    '</div><div class="setting-row"><div><strong>Audio output test</strong><small>Check your headphones before listening to a call.</small></div>' +
    action("Test sound","headphones","test-sound","") +
    '</div><div class="setting-row"><div><strong>Hospital data</strong><small>Refresh appointments, queues and roster.</small></div>' +
    action("Refresh","pulse","refresh","") +
    '</div><div class="setting-row"><div><strong>Supervisor session</strong><small>Sign out of this workstation.</small></div>' +
    '</div></div>';
}
function drawWorkspace() {
  const key = view();
  workspace.innerHTML = ["live","handoffs"].includes(key) ? renderBoard(key) : renderData(key);
}
function drawDetail() {
  const row = rowById(detailId);
  if (!row) return;
  const name = id(row);
  $("#drawer").innerHTML = '<header class="drawer-head"><h2 id="call-detail-title">' + esc(name) + '</h2>' +
    '<button class="icon-btn" data-action="close-detail" aria-label="Close call details">' + icon("close") +
    '</button></header><div class="drawer-content"><div>' + callBadge(row) + '</div>' +
    '<p><strong>' + esc(intents[row.intent] ?? words(row.intent)) + '</strong></p><p>' +
    esc(summaries[row.summary_code] ?? "Call activity is being updated.") + '</p>' +
    '<div class="drawer-meta"><div><small>Session ID</small><code>' + esc(row.call_id) +
    '</code></div><div><small>Call status</small>' + esc(callStatus(row)) + '</div><div><small>Started (IST)</small>' +
    esc(when(row.started_at)) + '</div><div><small>Duration</small><span data-duration="' + esc(row.call_id) + '">' +
    duration(row) + '</span></div></div><div class="panel-actions">' +
    (isLive(row) ? action("Listen live","headphones","listen",row.call_id) +
      action("Take over","mic","takeover",row.call_id,row.priority===2 ? "critical":"primary") : "") +
    (isLive(row) && row.priority && !row.acknowledged ? action("Acknowledge","shield","acknowledge",row.call_id) : "") +
    '</div></div>';
}
function render() {
  const key = view();
  const [title, label] = views[key];
  $("#view-title").textContent = title;
  $("#section-label").textContent = label;
  document.querySelectorAll("nav a[data-view]").forEach((a)=>{
    if (a.dataset.view===key) a.setAttribute("aria-current","page"); else a.removeAttribute("aria-current");
  });
  drawMetrics();
  drawWorkspace();
}

async function playAlert(force = false) {
  if (!force && !alerts) return;
  try {
    alertContext ||= new AudioContext();
    await alertContext.resume();
    const now = alertContext.currentTime;
    [640,900].forEach((pitch,index)=>{
      const osc = alertContext.createOscillator();
      const gain = alertContext.createGain();
      osc.frequency.value = pitch;
      osc.connect(gain).connect(alertContext.destination);
      const start=now+index*.13;
      gain.gain.setValueAtTime(.08,start);
      gain.gain.exponentialRampToValueAtTime(.001,start+.11);
      osc.start(start);
      osc.stop(start+.12);
    });
  } catch { if (force) toast("The browser could not play the alert tone."); }
}
function toggleSound() {
  alerts = !alerts;
  localStorage.setItem("sahay-alerts",String(alerts));
  $("#sound-top").setAttribute("aria-label",alerts ? "Mute alert sound" : "Enable alert sound");
  $("#sound-top").innerHTML = icon(alerts ? "volume" : "mute");
  if (alerts) playAlert(true);
  drawWorkspace();
}

const audio = { socket:null,context:null,next:new Map(),sources:new Map(),stage:"",call:null,mic:null,node:null,requested:false };
function stopTracks() {
  audio.node?.disconnect();
  audio.node = null;
  audio.mic?.getTracks().forEach((track)=>track.stop());
  audio.mic=null;
}
function disconnectAudio() {
  const socket = audio.socket;
  audio.socket=null;
  socket?.close();
  stopTracks();
  audio.context?.close().catch(()=>{});
  audio.context=null;
  audio.next.clear();
  audio.sources.clear();
  audio.stage="";
  audio.call=null;
  audio.requested=false;
  $("#audio-dock").hidden=true;
}
function dock(stage) {
  audio.stage=stage;
  $("#dock-status").textContent = {
    connecting:"Connecting to audio…",listening:"Listening · microphone muted",
    takeover:"Supervisor microphone live",waiting:"Connecting supervisor microphone…"
  }[stage];
  $("#dock-takeover").hidden=stage==="takeover";
  $("#dock-takeover").disabled=stage!=="listening";
  $("#dock-release").hidden=stage!=="takeover";
}
function clearTrack(track) {
  for (const src of audio.sources.get(track) ?? []) { try { src.stop(); } catch {} }
  audio.sources.delete(track);
  audio.next.delete(track);
}
function playFrame(data) {
  const context = audio.context;
  if (!context || data.byteLength<3) return;
  const view = new DataView(data);
  const track=view.getUint8(0);
  if (track===3 && audio.stage==="takeover") return;
  if (![1,2,3].includes(track)) return;
  const len=Math.floor((data.byteLength-1)/2);
  const buffer=context.createBuffer(1,len,track===1 ? 16000 : 24000);
  const output=buffer.getChannelData(0);
  for(let i=0;i<len;i++) output[i]=view.getInt16(1+i*2,true)/32768;
  const source=context.createBufferSource();
  source.buffer=buffer;
  source.connect(context.destination);
  let next=audio.next.get(track) ?? 0;
  const now=context.currentTime;
  if(next>now+.32) { clearTrack(track); next=0; }
  const start=Math.max(next,now+.018);
  const list = audio.sources.get(track) ?? new Set();
  audio.sources.set(track,list);
  list.add(source);
  source.onended=()=>list.delete(source);
  audio.next.set(track,start+buffer.duration);
  source.start(start);
}
async function requestTakeover() {
  const socket=audio.socket;
  if (!socket || socket.readyState!==WebSocket.OPEN || audio.stage!=="listening") return;
  dock("waiting");
  try {
    const stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true,noiseSuppression:true}});
    if(socket!==audio.socket) { stream.getTracks().forEach((track)=>track.stop()); return; }
    audio.mic=stream;
    await audio.context.audioWorklet.addModule("/supervisor/assets/pcm-capture.js");
    if(socket!==audio.socket) return;
    const input=audio.context.createMediaStreamSource(stream);
    const node=new AudioWorkletNode(audio.context,"supervisor-pcm");
    const silence=audio.context.createGain();
    silence.gain.value=0;
    input.connect(node).connect(silence).connect(audio.context.destination);
    audio.node=node;
    node.port.onmessage=({data})=>{
      if(audio.stage==="takeover" && socket.readyState===WebSocket.OPEN && socket.bufferedAmount<12000) socket.send(data);
    };
    socket.send(JSON.stringify({type:"takeover"}));
  } catch {
    stopTracks();
    if(socket===audio.socket) { dock("listening"); toast("Microphone unavailable. You can continue listening."); }
  }
}
async function connectAudio(key, takeover = false) {
  const row=rowById(key);
  if(!isLive(row)) { toast("This call is no longer live."); return; }
  if(dialog.open) dialog.close();
  if(audio.call===key && audio.socket) { if(takeover) requestTakeover(); return; }
  disconnectAudio();
  const context=new AudioContext({sampleRate:24000});
  audio.context=context;
  audio.call=key;
  audio.requested=takeover;
  $("#audio-dock").hidden=false;
  $("#dock-title").textContent=id(row);
  dock("connecting");
  try { await context.resume(); } catch { if(audio.context===context) disconnectAudio(); return; }
  if(audio.context!==context) return;
  const socket=new WebSocket((location.protocol==="https:" ? "wss:" : "ws:")+"//"+location.host+T+"/calls/"+encodeURIComponent(key)+"/audio");
  audio.socket=socket;
  socket.binaryType="arraybuffer";
  socket.onmessage=(event)=>{
    if(audio.socket!==socket) return;
    if(event.data instanceof ArrayBuffer) { playFrame(event.data); return; }
    const value=JSON.parse(event.data);
    if(value.type==="clear_ai") clearTrack(2);
    if(value.type==="staff_connected") dock("takeover");
    if(value.type==="listening") {
      dock("listening");
      if(audio.requested) { audio.requested=false; requestTakeover(); }
    }
    if(value.type==="error") { stopTracks(); dock("listening"); toast(value.message); }
    if(value.type==="ended") { disconnectAudio(); toast("The call ended."); }
  };
  socket.onclose=()=>{ if(audio.socket===socket){ disconnectAudio(); toast("Live audio disconnected."); } };
}
$("#dock-takeover").addEventListener("click",requestTakeover);
$("#dock-release").addEventListener("click",()=>{
  const socket=audio.socket;
  if(socket?.readyState===WebSocket.OPEN) {
    stopTracks();
    socket.send(JSON.stringify({type:"release"}));
  }
});
$("#dock-stop").addEventListener("click",disconnectAudio);

const resetDialog = $("#appointment-reset");
const resetText = $("#appointment-reset-text");
const resetButton = $("#appointment-reset-delete");
const resetCancel = $("#appointment-reset-cancel");
const resetSummary = $("#appointment-reset-summary");
const resetError = $("#appointment-reset-error");
let resetPreview = null;
let resetBusy = false;

function syncResetControls() {
  const canConfirm = Boolean(resetPreview?.count) && !resetBusy;
  resetText.disabled = !canConfirm;
  resetButton.disabled = !canConfirm || resetText.value !== "DELETE ALL";
  resetCancel.disabled = resetBusy;
}
function resetRequest(body) {
  return api("/edit/clear_appointments", {
    method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)
  });
}
async function openAppointmentReset() {
  if (resetDialog.open) return;
  resetPreview = null;
  resetText.value = "";
  resetError.hidden = true;
  resetSummary.textContent = "Checking the total appointment count…";
  syncResetControls();
  resetDialog.showModal();
  const opening = {};
  resetPreview = opening;
  try {
    const preview = await resetRequest({});
    if (!resetDialog.open || resetPreview !== opening) return;
    resetPreview = {...preview, requestId:crypto.randomUUID()};
    resetSummary.textContent = preview.count
      ? `This will delete ${preview.count} ${preview.count===1 ? "appointment" : "appointments"} across the whole demo hospital.`
      : "There are no appointments to delete.";
    syncResetControls();
    if (preview.count) resetText.focus();
  } catch (error) {
    if (resetPreview !== opening) return;
    resetSummary.textContent = "";
    resetError.textContent = error.message;
    resetError.hidden = false;
  }
}
resetDialog.addEventListener("close",()=>{ resetPreview=null; });
resetDialog.addEventListener("cancel",event=>{ if (resetBusy) event.preventDefault(); });
resetCancel.addEventListener("click",()=>resetDialog.close());
resetText.addEventListener("input",syncResetControls);
$("#appointment-reset-form").addEventListener("submit",async event=>{
  event.preventDefault();
  if (resetButton.disabled || !resetPreview || resetBusy) return;
  resetBusy = true;
  resetError.hidden = true;
  syncResetControls();
  try {
    const result = await resetRequest({
      confirmation:resetText.value, request_id:resetPreview.requestId, snapshot:resetPreview.snapshot
    });
    resetDialog.close();
    if (hospital) hospital = {...hospital, visits:[], queue:[], schedule:[]};
    drawWorkspace();
    await Promise.all([refreshHospital(),feed.reload()]);
    toast(`Deleted ${result.deleted_count} ${result.deleted_count===1 ? "appointment" : "appointments"}.`);
  } catch (error) {
    resetError.textContent = error.message || "The appointments could not be deleted.";
    resetError.hidden = false;
    if (error.status===409 && error.message.includes("review the new count")) {
      resetPreview = null;
      resetText.value = "";
    }
  } finally {
    resetBusy = false;
    syncResetControls();
  }
});

document.addEventListener("click",async(event)=>{
  const button=event.target.closest("button[data-action]");
  if(!button) return;
  const { action:task,id:key }=button.dataset;
  try {
    if(task==="detail") { $("#toast").hidden=true; detailId=key; drawDetail(); if(!dialog.open) dialog.showModal(); }
    if(task==="close-detail") dialog.close();
    if(task==="listen" || task==="takeover") { $("#toast").hidden=true; await connectAudio(key,task==="takeover"); }
    if(task==="acknowledge") {
      await api("/calls/"+encodeURIComponent(key)+"/acknowledge",{method:"POST"});
      toast("Alert acknowledged.");
    }
    if(task==="filter") {
      filter=key;
      if(view()==="handoffs" && key!=="handoff") location.hash="live"; else drawWorkspace();
    }
    if(task==="layout") { layout=key;localStorage.setItem("sahay-layout",key);drawWorkspace(); }
    if(task==="sound") toggleSound();
    if(task==="test-sound") playAlert(true);
    if(task==="today") { date=hospital?.today ?? isoDay();await refreshHospital(); }
    if(task==="refresh") await refreshHospital();
    if(task==="clear-appointments") await openAppointmentReset();
    if(task==="refresh-reports" || task==="review-report") {
      button.disabled=true;
      try { await refreshReportRequests(task==="review-report" ? key : undefined); }
      finally { if(button.isConnected) button.disabled=false; }
    }
  } catch (error) { toast(error.message || "That action could not be completed."); }
});
workspace.addEventListener("change",(event)=>{
  const value=event.target.value;
  if(event.target.dataset.input==="day" && value) { date=value;refreshHospital(); }
  if(event.target.dataset.input==="department") { department=value;doctor="";drawWorkspace(); }
  if(event.target.dataset.input==="doctor") { doctor=value;drawWorkspace(); }
});
$("#sound-top").addEventListener("click",toggleSound);
$("#notifications").addEventListener("click",()=>location.hash="handoffs");
$("#menu").addEventListener("click",()=>{
  const folded=shell.classList.toggle("collapsed");
  $("#menu").setAttribute("aria-expanded",String(!folded));
});
if(matchMedia("(max-width:650px)").matches){
  shell.classList.add("collapsed"); $("#menu").setAttribute("aria-expanded","false");
}
document.querySelector("nav").addEventListener("click",(event)=>{
  if(event.target.closest("a[data-view]") && matchMedia("(max-width:650px)").matches){
    shell.classList.add("collapsed"); $("#menu").setAttribute("aria-expanded","false");
  }
});
search.addEventListener("input",drawWorkspace);
document.addEventListener("keydown",(event)=>{
  if(signedIn && event.key==="/" && !["INPUT","TEXTAREA"].includes(document.activeElement?.tagName)){
    event.preventDefault(); search.focus();
  }
});
window.addEventListener("hashchange",()=>{
  search.value="";department="";doctor="";render();
  if(signedIn && view()==="report-requests") void refreshReportRequests();
  if(signedIn && view()==="hospital-data") void refreshHospitalData();
});
dialog.addEventListener("close",()=>detailId=null);
function tick() {
  const now=new Date().toISOString();
  $("#header-clock").textContent=time(now)+" IST";
  $("#today-label").textContent=dateFmt.format(new Date())+" · IST";
  document.querySelectorAll("[data-duration]").forEach((el)=>{
    const row=rowById(el.dataset.duration);
    if(row) el.textContent=duration(row);
  });
}
$("#sound-top").innerHTML=icon(alerts?"volume":"mute");
$("#sound-top").setAttribute("aria-label",alerts?"Mute alert sound":"Enable alert sound");
tick();setInterval(tick,1000);
render();
refreshHospital();
