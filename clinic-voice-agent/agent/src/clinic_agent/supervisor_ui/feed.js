const locales = ["en-IN","hi-IN","kn-IN","mr-IN","ml-IN","gu-IN","ta-IN"];
const demoChannels={email:"Email",whatsapp:"WhatsApp",sms:"SMS",voice_outbound:"Voice",calendar:"Google Calendar"};
const localDateTime = new Intl.DateTimeFormat("sv-SE", {timeZone:"Asia/Kolkata",year:"numeric",month:"2-digit",
  day:"2-digit",hour:"2-digit",minute:"2-digit",hourCycle:"h23"});
const indiaTime = (value) => value ? localDateTime.format(new Date(value)).replace(" ","T") : "";
const nowDay = () => indiaTime(new Date()).slice(0,10);
const names = {patient:"Patient",doctor:"Doctor",department:"Department",slot:"Appointment slot",oncall:"On-call roster",
  knowledge:"Hospital knowledge",appointment:"Appointment",swap:"Appointment swap",report:"Patient report",waitlist:"Waitlist"};
const fieldNames = {display_name:"Full name",date_of_birth:"Date of birth",preferred_language:"Preferred language",
  notes_for_voice:"Approved follow-up note",phone_e164:"Phone in international format",email:"Email",
  department_code:"Department",languages:"Supported languages",consultation_minutes:"Minutes per visit",
  starts_at:"Starts (IST)",ends_at:"Ends (IST)",is_open:"Availability",doctor_code:"Clinician",extension:"Extension",
  start_local:"Starts (IST)",end_local:"Ends (IST)",effective_from:"Effective from",voice_answer:"Approved voice answer (spoken by AI)",summary_for_voice:"Approved voice summary",
  occurred_on:"Date of entry",visit_kind:"Visit type",kind:"Entry type",schedule_date:"Schedule date",reason:"Reason for change",upload_id:"Uploaded file",other:"Other appointment",slot_code:"New slot",preferred_on:"Preferred date"};

export function installFeed({api,esc,displayName,getHospital,refreshHospital,refreshHospitalData,refreshReportRequests,toast}) {
  const modal=document.querySelector("#staff-editor");
  const body=document.querySelector("#staff-editor-body");
  const label=document.querySelector("#publication-label");
  let summary=null;
  let hospitalSources=null;
  let hospitalSourcesError="";
  let requestKey=null;
  let editorGeneration=0;
  const encode=encodeURIComponent;
  const show=(title,content)=>{
    body.innerHTML='<header class="staff-editor-header"><h2 id="staff-editor-title">'+esc(title)+'</h2>'+
      '<button type="button" class="button" data-feed="close">Close</button></header>'+
      '<div class="staff-editor-content"><p id="staff-editor-error" class="inline-alert" role="alert" hidden></p>'+content+'</div>';
    if(!modal.open) modal.showModal();
  };
  const fail=(error)=>{
    const item=body.querySelector("#staff-editor-error");
    if(!modal.open || !item) { toast(error.message);return; }
    item.textContent=error.message;
    item.hidden=false;
  };
  const route=(operation,query={})=>"/edit/"+operation+"?"+new URLSearchParams(query);
  const record=(entity,target)=>api(route("record",{entity,target}));
  async function post(operation,data){
    return api("/edit/"+operation,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)});
  }
  async function reload(){
    try {
      summary=await api("/edit/overview");
      label.textContent="Live rev "+summary.revision;
      document.querySelector("#publish-top").textContent="Feed to AI"+(summary.drafts.length ? " ("+summary.drafts.length+")" : "");
    } catch {
      summary=null;
      label.textContent="Feed unavailable";
    }
    return summary;
  }
  async function reloadHospitalData() {
    try {
      hospitalSources=await api(route("knowledge_list"));
      hospitalSourcesError="";
    } catch (error) {
      hospitalSources=null;
      hospitalSourcesError=error.message;
    }
  }
  function hospitalData() {
    const rows=(hospitalSources||[]).map(source=>'<li><div><strong>'+esc(source.title)+'</strong><small>'+
      esc(source.file_name+" · "+source.language+" · "+(source.published_at ? "Live for Sahay" : "Unpublished"))+
      '</small></div><button class="button compact" type="button" data-feed="hospital-file" data-target="'+
      esc(source.id)+'">Review</button></li>').join("");
    return '<section class="staff-knowledge"><div class="staff-actions">'+
      '<button class="button primary" type="button" data-feed="hospital-upload">Upload files</button> '+
      '<button class="button" type="button" data-feed="hospital-test">Test a question</button></div>'+
      '<p>Use hospital-wide information that patients may hear. Keep individual reports in Patient Directory.</p>'+
      (hospitalSourcesError ? '<p role="alert">'+esc(hospitalSourcesError)+'</p>' : '')+
      '<ul class="staff-items">'+(rows||'<li>'+(hospitalSources ? 'No files uploaded.' : 'No file list loaded.')+'</li>')+'</ul></section>';
  }
  function hospitalDocument(doc) {
    const original=esc("/supervisor/api"+route("knowledge_read",{id:doc.id}));
    show("Review hospital data",'<p><a href="'+original+'">Download original</a></p>'+
      '<form class="staff-form" data-feed-form="hospital-publish" data-target="'+esc(doc.id)+'" data-version="'+esc(doc.version)+'">'+
      input("title",doc.title,"text","required maxlength=160")+
      select("language",locales.map(l=>[l,l]),doc.language)+
      '<p>Check the extracted text. Use short, complete factual sentences and remove anything private or outdated.</p>'+
      textarea("text",doc.published_text||doc.extracted_text,100000)+
      '<label><input type="checkbox" name="confirmed" required> I reviewed this text and approved it for callers.</label>'+
      '<button class="button primary" type="submit">Feed file to AI</button></form>'+
      (doc.published_at ? '<form class="staff-form" data-feed-form="hospital-unpublish" data-target="'+esc(doc.id)+'" data-version="'+esc(doc.version)+'">'+
        '<button class="button" type="submit">Unpublish file</button></form>' : ''));
  }
  const editButton=(entity,target,text="Edit")=>'<button type="button" class="button compact" data-feed="edit" data-entity="'+
    esc(entity)+'" data-target="'+esc(target)+'">'+esc(text)+'</button>';
  function options(items,value) {
    return items.map(([key,title])=>'<option value="'+esc(key)+'"'+(String(key)===String(value) ? ' selected' : '')+'>'+esc(title)+'</option>').join("");
  }
  const field=(key,input)=>'<label class="staff-field"><span>'+esc(fieldNames[key] ?? key.replaceAll("_"," "))+'</span>'+input+'</label>';
  const input=(key,value,type="text",attrs="")=>field(key,'<input name="'+key+'" type="'+type+'" value="'+esc(value)+'" '+attrs+'>');
  const select=(key,items,value)=>field(key,'<select name="'+key+'">'+options(items,value)+'</select>');
  const textarea=(key,value,max=8000)=>field(key,'<textarea name="'+key+'" maxlength="'+max+'">'+esc(value)+'</textarea>');
  function form(entity,target,row,fields,pending) {
    return '<form class="staff-form" data-feed-form="stage" data-entity="'+esc(entity)+'" data-target="'+esc(target)+
      '" data-version="'+esc(row.version)+'">'+(pending ?
        '<p role="status">Draft saved. Publish it to use these details for report email.</p>'+
        '<fieldset class="staff-fields" disabled style="border:0;padding:0;margin:0">'+fields+'</fieldset>'+
        '<button class="button primary" type="button" data-feed="review-feed" data-target="'+esc(pending.id)+'">Review saved draft</button></form>' :
        '<div class="staff-fields">'+fields+'</div>'+
      '<button class="button primary" type="submit">Save draft</button></form>');
  }
  const journeyKinds={condition:"Recorded condition",care_task:"Next action",visit_note:"Visit note",conversation:"Conversation summary"};
  const journeyActions={book:"Appointment booked",reschedule:"Appointment rescheduled",cancel:"Appointment cancelled",
    check_in:"Patient checked in",join_waitlist:"Added to waitlist"};
  const visitKinds={dressing_follow_up:"Dressing follow-up",follow_up:"Follow-up"};
  const visitStates={booked:"Booked",checked_in:"Checked in",consulting:"In consultation",
    completed:"Completed",cancelled:"Cancelled"};
  const journeyEndpoint=(target)=>api(route("patient_journey",{patient_code:target}));
  function journeyForm(target,entry) {
    const type=entry?.kind || "condition";
    const withStatus=type==="condition" || type==="care_task";
    return '<form class="staff-form journey-form" data-feed-form="journey-entry" data-target="'+esc(target)+
      '" data-id="'+esc(entry?.id||crypto.randomUUID())+'" data-version="'+esc(entry?.version||0)+'">'+
      (entry ? '<input type="hidden" name="kind" value="'+esc(entry.kind)+'">' :
        select("kind",Object.entries(journeyKinds),type))+
      '<div class="staff-fields">'+
      input("title",entry?.title,"text","required minlength=2 maxlength=120")+
      input("occurred_on",entry?.occurred_on||nowDay(),"date",'required min="1900-01-01" max="'+nowDay()+'"')+'</div>'+
      '<div data-journey-status'+(withStatus?'':' hidden')+'>'+
      select("status",[["open",type==="care_task"?"Open":"Active"],["closed",type==="care_task"?"Done":"Resolved"]],
        entry?.status||"open")+'</div>'+
      field("description",'<textarea name="description" maxlength="2000" required>'+esc(entry?.description||"")+'</textarea>')+
      '<button class="button primary" type="submit">'+(entry?"Save changes":"Add to patient record")+'</button></form>';
  }
  function journeyEntry(target,entry) {
    const status=entry.status ? (entry.kind==="condition" ?
      (entry.status==="open"?"Active":"Resolved"):(entry.status==="open"?"Open":"Done")) : "";
    return '<li class="journey-entry"><div><strong>'+esc(entry.title)+'</strong><small>'+
      esc([journeyKinds[entry.kind],entry.occurred_on,status].filter(Boolean).join(" · "))+'</small>'+
      '<p class="journey-description">'+esc(entry.description)+'</p></div>'+
      '<details class="journey-edit"><summary>Edit entry</summary>'+journeyForm(target,entry)+'</details></li>';
  }
  function journeyVisit(visit,upcoming) {
    const status=visit.status==="booked" && !upcoming ? "Past booking" : visitStates[visit.status]||visit.status;
    return '<li><div><strong>'+esc(visitKinds[visit.visit_kind]||"Appointment")+'</strong><small>'+
      esc(indiaTime(visit.starts_at).replace("T"," ")+" IST · "+displayName(visit.doctor)+" · "+visit.department)+'</small><small>'+
      esc(visit.code+" · "+status)+'</small></div>'+
      (upcoming ? '<button type="button" class="button compact" data-feed="journey-appointment" data-target="'+esc(visit.code)+
        '" data-day="'+esc(indiaTime(visit.starts_at).slice(0,10))+'">Manage booking</button>' : '')+'</li>';
  }
  function patientVisits(visits) {
    const upcoming=visits.filter(v=>v.status==="booked" && Date.parse(v.starts_at)>Date.now());
    const history=visits.filter(v=>!upcoming.includes(v)).reverse();
    const list=(rows,isUpcoming,empty)=>'<ul class="staff-items">'+
      (rows.map(v=>journeyVisit(v,isUpcoming)).join("")||'<li>'+empty+'</li>')+'</ul>';
    return '<section class="staff-subpanel" aria-label="Appointments">'+
      '<h3>Upcoming appointments &amp; follow-ups</h3>'+list(upcoming,true,"No upcoming appointments.")+
      '<h3>Visit history</h3>'+list(history,false,"No previous visits or cancelled bookings on file.")+'</section>';
  }
  const refreshingVisits=new WeakSet();
  const visitSnapshots=new WeakMap();
  async function refreshPatientVisits() {
    const panel=body.querySelector("[data-patient-visits]");
    if(!modal.open || document.hidden || !panel || refreshingVisits.has(panel)) return;
    refreshingVisits.add(panel);
    try {
      const journey=await journeyEndpoint(panel.dataset.patientVisits);
      if(!panel.isConnected || !modal.open) return;
      const content=patientVisits(journey.visits);
      if(content!==visitSnapshots.get(panel)){
        if(panel.innerHTML!==content) panel.innerHTML=content;
        visitSnapshots.set(panel,content);
      }
    } catch { /* Keep the last confirmed schedule until the next refresh. */ }
    finally { refreshingVisits.delete(panel); }
  }
  function staffBookingForm(target) {
    return '<details class="journey-details journey-booking"><summary>Book follow-up</summary>'+
      '<form class="staff-form" data-feed-form="book-follow-up" data-target="'+esc(target)+'" data-id="'+crypto.randomUUID()+'">'+
      '<div class="staff-fields">'+
      input("schedule_date","","date",'required min="'+nowDay()+'"')+
      select("visit_kind",Object.entries(visitKinds),"follow_up")+'</div>'+
      select("slot_code",[["","Choose a schedule date first"]],"")+
      '<label><input type="checkbox" name="confirmed" required> The patient confirmed the selected time.</label>'+
      '<button type="submit" class="button primary">Confirm booking</button></form></details>';
  }
  function renderPatientJourney(target,journey,note) {
    const openTasks=journey.entries.filter(e=>e.kind==="care_task" && e.status==="open");
    const conditions=journey.entries.filter(e=>e.kind==="condition").sort((a,b)=>Number(b.status==="open")-Number(a.status==="open"));
    const activity=[
      ...journey.entries.filter(e=>e.kind!=="condition" && !openTasks.includes(e)).map(e=>({
        date:e.occurred_on,html:journeyEntry(target,e),
      })),
      ...journey.actions.filter(a=>journeyActions[a.action]).map(a=>({
        date:indiaTime(a.created_at),html:'<li><div><strong>'+esc(journeyActions[a.action])+'</strong><small>'+
          esc(["Logged "+indiaTime(a.created_at).replace("T"," ")+" IST",a.reference,
            a.source==="dashboard"?"Staff dashboard":""].filter(Boolean).join(" · "))+'</small>'+
          (a.starts_at ? '<small>'+esc("Visit "+indiaTime(a.starts_at).replace("T"," ")+" IST"+(a.doctor?" · "+displayName(a.doctor):""))+'</small>' : '')+
          '</div></li>',
      })),
      ...journey.report_requests.map(r=>({
        date:indiaTime(r.requested_at),html:'<li><div><strong>'+esc({blood:"Blood report request",lab:"Lab report request",report:"Report copy request"}[r.category])+
          '</strong><small>'+esc(indiaTime(r.requested_at).replace("T"," ")+" IST · "+(r.reviewed_at?"Reviewed":"Awaiting review"))+
          '</small></div>'+(!r.reviewed_at?pickupButton(r.reference,target):'')+'</li>',
      })),
    ].sort((a,b)=>b.date.localeCompare(a.date));
    return '<div data-patient-visits="'+esc(target)+'">'+patientVisits(journey.visits)+'</div>'+
      '<section class="staff-subpanel"><h3>Care tasks &amp; follow-up note</h3>'+
      (note ? '<p class="journey-note"><strong>Approved note for Sahay</strong><br>'+esc(note)+'</p>' : '')+
      '<ul class="staff-items">'+(openTasks.map(e=>journeyEntry(target,e)).join("")||
      '<li>No open care tasks.</li>')+'</ul>'+staffBookingForm(target)+'</section>'+
      '<section class="staff-subpanel"><header class="journey-heading"><h3>Recorded conditions</h3></header>'+
      '<ul class="staff-items">'+(conditions.map(e=>journeyEntry(target,e)).join("")||'<li>No conditions recorded by staff.</li>')+'</ul></section>'+
      '<details class="staff-subpanel journey-details"><summary>Add a condition, care task, or note</summary>'+journeyForm(target)+'</details>'+
      '<section class="staff-subpanel"><h3>Recent activity</h3><ul class="staff-items">'+
      (activity.map(a=>a.html).join("")||'<li>No activity recorded yet.</li>')+'</ul></section>';
  }
  function reports(row) {
    const items=row.reports.map(report=>{
      const id=esc(report.code);
      const preview=report.has_file ? ' <a class="button compact" target="_blank" rel="noopener" href="/supervisor/api'+
        esc(route("read_report",{target:report.code}))+'">Open original</a>' : "";
      const withdraw=report.status==="released" ? ' <button type="button" class="button compact" data-feed="withdraw" data-target="'+
        id+'" data-version="'+esc(report.revision)+'">Withdraw</button>' : "";
      return '<li><div><strong>'+esc(report.title)+'</strong><small>'+id+' · '+esc(report.status)+' · Rev '+esc(report.revision)+
        '</small></div><div>'+preview+withdraw+'</div></li>';
    }).join("");
    const uploads=(row.uploads||[]).map(upload=>'<li><div><strong>'+esc(upload.file_name)+'</strong><small>'+
      (upload.staged ? 'Awaiting Feed publication' : 'Awaiting review')+'</small></div>'+
      (upload.staged ? '' : '<button type="button" class="button compact" data-feed="review-upload" data-target="'+esc(upload.id)+
        '" data-entity="'+esc(row.code)+'">Review</button>')+'</li>').join("");
    return '<section class="staff-subpanel"><h3>Patient documents</h3><ul class="staff-items">'+
      (items+uploads||'<li>No reports on file.</li>')+'</ul><form class="staff-form" data-feed-form="upload" data-target="'+esc(row.code)+
      '"><label class="staff-field"><span>Upload original file</span><input name="file" type="file" accept=".pdf,.png,.jpg,.jpeg" required></label>'+
      '<button class="button" type="submit">Upload for review</button></form></section>';
  }
  function reviewUpload(uploaded,patient) {
    const candidates=uploaded.fields.candidates||[];
    const snippets=uploaded.fields.pages||[];
    const references=patient.reports.map(r=>[r.code,r.title+" · "+r.code]);
    show("Review patient document",'<p>'+esc(displayName(patient.display_name)+" · "+patient.code)+'</p>'+
      '<a class="button" target="_blank" rel="noopener" href="/supervisor/api'+
      esc(route("read_upload",{id:uploaded.id}))+'">Open original</a><ul class="staff-items">'+
      (candidates.map(c=>'<li><div><strong>'+esc(c.label)+'</strong><small>'+esc(c.value+" · Page "+c.page)+'</small></div></li>').join("")||
       '<li>Manual review required.</li>')+'</ul>'+snippets.map(s=>'<details><summary>Page '+esc(s.page)+' excerpt</summary><pre>'+
      esc(s.excerpt)+'</pre></details>').join("")+
      '<form class="staff-form" data-feed-form="report" data-target="'+esc(uploaded.id)+'">'+
      select("report",[["","New report"],...references],"")+input("title",candidates.find(c=>c.label==="Report type")?.value||"","text","required maxlength=150")+
      textarea("summary_for_voice","",180)+'<button type="submit" class="button primary">Approve and stage report</button></form>');
  }
  async function openPickup(reference,target) {
    const generation=++editorGeneration;
    show("Issue report pickup code",'<p>Loading released files…</p>');
    const patient=await record("patient",target);
    if(generation!==editorGeneration || !modal.open) return;
    const available=patient.reports.filter(report=>report.status==="released" && report.has_file);
    const title="Issue pickup code · "+displayName(patient.display_name);
    if(!available.length){
      show(title,'<p>There is no released file for this patient. Open the patient record to upload and publish the original.</p>'+
        editButton("patient",target,"Open patient"));
      return;
    }
    show(title,'<form class="staff-form" data-feed-form="pickup" data-target="'+esc(reference)+'">'+
      select("report",[["","Select a released report"],...available.map(r=>[r.code,r.title+" · "+r.code])],"")+
      '<label><input type="checkbox" name="release_verified" required> I verified that the recipient is authorized to receive this report.</label>'+
      '<button type="submit" class="button primary">Issue one-time code</button></form>');
  }
  function showDemoPreferences(target,preferences) {
    const panel=body.querySelector("[data-demo-preferences]");
    if(!panel || panel.dataset.demoPreferences!==target) return;
    panel.hidden=!preferences.eligible;
    if(!preferences.eligible) return;
    panel.innerHTML='<h3>Demo notifications</h3><p>Enabled channels automatically create previews after Feed publication.</p>'+
      '<div class="panel-actions">'+Object.entries(demoChannels).map(([channel,title])=>{
        const enabled=preferences.channels.includes(channel);
        return '<button type="button" class="button compact" aria-pressed="'+enabled+'" data-feed="demo-preference" data-target="'+
          esc(target)+'" data-entity="'+channel+'" data-version="'+Number(!enabled)+'">'+title+' · '+(enabled?'On':'Off')+'</button>';
      }).join("")+'</div>';
  }
  function showAppointmentEmail(target, settings) {
    const panel=body.querySelector("[data-appointment-email]");
    if(!panel || panel.dataset.appointmentEmail!==target || !settings.eligible) return;
    panel.hidden=false;
    let description="Gmail appointment emails are unavailable.";
    if(settings.configured) description=settings.verified ?
      "Send a confirmation on booking and a demo reminder about one minute later." :
      "Verify the demo mailbox in Report email before enabling appointment emails.";
    panel.innerHTML='<h3>Demo appointment email</h3><p>'+description+'</p>'+
      ((settings.verified && settings.configured) || settings.enabled ?
        '<form class="staff-form" data-feed-form="appointment-email" data-target="'+esc(target)+'" data-enable="'+(!settings.enabled)+'">'+
        (settings.enabled ? '' : '<label><input type="checkbox" name="verified" required> I confirm this verified demo mailbox can receive the booking and reminder.</label>')+
        '<button type="submit" class="button">'+(settings.enabled?'Disable appointment emails':'Enable appointment emails')+'</button></form>' : '');
  }
  function showReportEmail(target,preferences) {
    const panel=body.querySelector("[data-report-email]");
    if(!panel || panel.dataset.reportEmail!==target) return;
    panel.hidden=false;
    const readiness=preferences.configured ? "" : preferences.gmail_configured ?
      '<p>Gmail is configured. This patient has no released PDF approved for Gmail demo delivery.</p>' :
      '<p>Live email delivery is awaiting sender setup.</p>';
    const title='<h3>Report email</h3>'+readiness+
      (preferences.gmail_demo_available || preferences.gmail_configured ? '<button type="button" class="button compact" data-feed="check-gmail">Check Gmail connection</button>'+
        '<p role="status" data-gmail-status></p>' : '');
    if(!preferences.email) {
      panel.innerHTML=title+'<p>Save and publish an email address to verify it for report delivery.</p>';
      return;
    }
    const status=preferences.enabled ? 'Verified for report email' : 'Verification required';
    panel.innerHTML=title+'<p>'+esc(preferences.email)+' · '+status+'</p>'+
      '<form class="staff-form" data-feed-form="report-email" data-target="'+esc(target)+'" data-enable="'+(!preferences.enabled)+'">'+
      '<input type="hidden" name="email" value="'+esc(preferences.email)+'">'+
      (preferences.enabled ? '<button class="button" type="submit">Revoke email permission</button>' :
        '<p>Confirm after checking that the recipient owns this address and agreed to receive report emails.</p>'+
        '<button class="button primary" type="submit">Confirm address for report email</button>')+'</form>';
  }
  async function openEdit(entity,target,bookingDay) {
    const generation=++editorGeneration;
    show("Loading "+(names[entity]||"record"),'<p>Loading published values…</p>');
    const [published,drafts,journey]=await Promise.all([
      record(entity,target),entity==="patient" ? reload() : null,
      entity==="patient"?journeyEndpoint(target).catch(()=>null):null,
    ]);
    if(generation!==editorGeneration || !modal.open) return;
    const pending=drafts?.drafts.find(draft=>draft.entity===entity && draft.target===target);
    const row=pending ? {...published,...pending.patch} : published;
    const hospital=bookingDay ? await api("/hospital?date="+encode(bookingDay)) : getHospital();
    if(generation!==editorGeneration || !modal.open) return;
    const doctors=(hospital.directory.doctors||[]).map(d=>[d.doctor_code,displayName(d.doctor)]);
    const departments=(hospital.directory.departments||[]).map(d=>[d.code,d.name]);
    const deptOptions=departments.length ? departments : [[row.department_code,row.department_code]];
    let fields="", extra="";
    switch(entity){
      case "patient":
        fields=input("display_name",row.display_name,"text","required maxlength=100")+input("date_of_birth",row.date_of_birth,"date","required")+
          select("preferred_language",locales.map(l=>[l,l]),row.preferred_language)+input("phone_e164",row.phone_e164,"tel")+
          input("email",row.email,"email")+textarea("notes_for_voice",row.notes_for_voice,250);
        extra=reports(row)+'<section class="staff-subpanel" data-report-email="'+esc(target)+'" hidden></section>'+
          '<section class="staff-subpanel" data-appointment-email="'+esc(target)+'" hidden></section>'+
          '<section class="staff-subpanel" data-demo-preferences="'+esc(target)+'" hidden></section>';
        break;
      case "doctor":
        fields=input("display_name",row.display_name,"text","required maxlength=100")+select("department_code",deptOptions,row.department_code)+
          input("languages",row.languages.join(", "),"text","required")+input("consultation_minutes",row.consultation_minutes,"number","required min=5 max=90");
        break;
      case "department":
        fields=input("name",row.name,"text","required maxlength=100")+input("location",row.location,"text","required maxlength=160");
        break;
      case "slot":
        fields=input("starts_at",indiaTime(row.starts_at),"datetime-local","required")+input("ends_at",indiaTime(row.ends_at),"datetime-local","required")+
          select("is_open",[["true","Open"],["false","Blocked"]],row.is_open);
        break;
      case "oncall":
        fields=select("doctor_code",doctors,row.doctor_code)+input("extension",row.extension,"text","required pattern='[0-9]{3,5}'")+
          input("start_local",row.start_local.slice(0,5),"time","required")+input("end_local",row.end_local.slice(0,5),"time","required");
        break;
      case "waitlist":
        fields=input("preferred_on",row.preferred_on,"date","required")+select("status",[["waiting","Waiting"],["offered","Offered"],["closed","Closed"]],row.status);
        break;
      case "knowledge":
        fields=input("title",row.title,"text","required maxlength=160")+textarea("body",row.body)+textarea("voice_answer",row.voice_answer,300)+
          select("language",locales.map(l=>[l,l]),row.language||"en-IN")+input("effective_from",row.effective_from||nowDay(),"date","required")+
          select("active",[["true","Published when fed"],["false","Inactive"]],row.active!==false);
        break;
      case "appointment": {
        if(row.status!=="booked") { show("Appointment "+target,"<p>Changes are available for booked appointments.</p>");return;}
        const available=hospital.schedule.filter(s=>s.status==="available").map(s=>[s.slot_code,indiaTime(s.starts_at).replace("T"," ")+" · "+displayName(s.doctor)]);
        fields='<label class="staff-field"><span>Action</span><select name="action"><option value="move">Move to another slot</option>'+
          '<option value="cancel">Cancel appointment</option><option value="swap">Swap with another appointment</option>'+
          '<option value="check_in">Check in</option></select></label>'+
          '<div data-move>'+input("schedule_date",hospital.day,"date")+
          select("slot_code",[["","Select an available slot"],...available],"")+'</div>'+
          '<div data-swap hidden>'+select("other",[["","Select a booked appointment"],...hospital.visits.filter(v=>v.code!==target&&v.status==="booked")
            .map(v=>[v.code,indiaTime(v.starts_at).replace("T"," ")+" · "+displayName(v.patient)+" · "+displayName(v.doctor)])],"")+'</div>'+
          input("reason","","text","required maxlength=240");
        break;
      }
    }
    const editor=form(entity,target,row,fields,pending);
    if(entity==="patient"){
      const birthDate=published.date_of_birth && new Intl.DateTimeFormat("en-GB", {
        day:"numeric",month:"long",year:"numeric",timeZone:"UTC",
      }).format(new Date(published.date_of_birth+"T00:00:00Z"));
      show(displayName(published.display_name)+" · "+target,
        '<dl class="patient-identity"><div><dt>Date of birth</dt><dd>'+esc(birthDate||"Unavailable")+
        '</dd></div></dl><div data-patient-journey>'+ (journey?renderPatientJourney(target,journey,published.notes_for_voice):
          '<p role="status">Patient journey is temporarily unavailable.</p>')+'</div>'+
        '<details class="staff-subpanel journey-details"><summary>Patient details and Sahay’s approved note'+(pending?" · Draft saved":"")+
          '</summary>'+editor+'</details>'+
        '<details class="staff-subpanel journey-details"><summary>Documents and notifications</summary>'+extra+'</details>');
      body.querySelector("[data-patient-journey]").dataset.voiceNote=published.notes_for_voice||"";
    } else {
      show(names[entity]+" · "+target,editor+extra);
    }
    if(entity==="patient") {
      const [demo,email,appointments]=await Promise.allSettled([
        api(route("demo_preferences",{patient_code:target})),api(route("report_email",{target})),
        api(route("appointment_email",{patient_code:target})),
      ]);
      if(generation!==editorGeneration) return;
      if(demo.status==="fulfilled") showDemoPreferences(target,demo.value);
      if(appointments.status==="fulfilled") showAppointmentEmail(target,appointments.value);
      if(email.status==="fulfilled") showReportEmail(target,email.value);
      else {
        const panel=body.querySelector("[data-report-email]");
        if(panel && panel.dataset.reportEmail===target) {
          panel.hidden=false;
          panel.innerHTML='<h3>Report email</h3><p>Email settings are temporarily unavailable.</p>';
        }
      }
    }
  }
  async function refreshLedger(){
    const ledger=body.querySelector("[data-notification-ledger]");
    if(!ledger) return;
    try {
      const {jobs}=await api("/edit/demo_previews");
      if(!ledger.isConnected) return;
      ledger.innerHTML=jobs.map(job=>'<li><div><strong>'+esc(job.event_type.replaceAll("_"," "))+'</strong><small>'+
        esc(job.patient_code+" · "+(demoChannels[job.channel]||job.channel)+" · "+job.reference+
          (job.scheduled_for ? " · "+indiaTime(job.scheduled_for).replace("T"," ")+" IST" : ""))+'</small>'+
        (job.content ? '<p>'+esc(job.content)+'</p>' : '')+'</div><span class="badge">'+
        esc(job.channel==="email" && job.status==="sent" ? "Gmail accepted" : job.status)+'</span></li>').join("")||
        '<li>No notification jobs.</li>';
    } catch {
      if(ledger.isConnected) ledger.innerHTML='<li>Notification status is temporarily unavailable.</li>';
    }
  }
  function showFeed(focusedDraft){
    if(!summary) throw new Error("The Feed service is unavailable. Please retry.");
    const drafts=summary.drafts.map(d=>{
      const rows=Object.entries(d.patch).filter(([key])=>key!=="upload_id").map(([key,value])=>
        '<tr><th>'+esc(fieldNames[key]??key)+'</th><td>'+esc(d.before_values[key]??"—")+'</td><td>'+esc(value??"—")+'</td></tr>').join("");
      return '<article class="staff-draft"><header><label><input type="checkbox" name="ids" value="'+esc(d.id)+
        '"'+(!focusedDraft || focusedDraft===d.id ? ' checked' : '')+'> '+esc(names[d.entity]||d.entity)+' · '+esc(d.target)+'</label><button type="button" class="button compact" data-feed="discard" data-target="'+
        esc(d.id)+'">Discard draft</button></header><div class="table-wrap"><table><thead><tr><th>Field</th><th>Published</th><th>Draft</th></tr></thead><tbody>'+
        rows+'</tbody></table></div></article>';
    }).join("");
    show("Feed to AI",'<form class="staff-form" data-feed-form="publish">'+(drafts||'<p>No pending drafts.</p>')+
      (drafts?'<button class="button primary" type="submit">Publish selected drafts</button>':'')+'</form>'+
      '<section class="staff-subpanel"><h3>Notification queue</h3><ul class="staff-items" data-notification-ledger><li>Loading…</li></ul></section>');
    void refreshLedger();
  }
  setInterval(()=>{if(modal.open && !document.hidden) void refreshLedger();},6000);
  setInterval(()=>void refreshPatientVisits(),5000);
  document.querySelector("#publish-top").addEventListener("click",async()=>{
    try { await reload(); showFeed(); } catch(error){fail(error);}
  });
  modal.addEventListener("close",()=>{editorGeneration++;body.replaceChildren();});
  document.addEventListener("click",async(event)=>{
    const button=event.target.closest("button[data-feed]");
    if(!button) return;
    const {feed,entity,target,version}=button.dataset;
    try {
      if(feed==="close") modal.close();
      if(feed==="review-feed"){await reload();showFeed(target);}
      if(feed==="edit") await openEdit(entity,target);
      if(feed==="journey-appointment") await openEdit("appointment",target,button.dataset.day);
      if(feed==="hospital-upload"){
        show("Upload hospital data",'<form class="staff-form" data-feed-form="hospital-upload">'+
          '<label class="staff-field"><span>Source files</span><input type="file" name="file" accept=".pdf,.png,.jpg,.jpeg,.txt,.md,.csv" multiple required></label>'+
          '<p>PDF, PNG, JPEG, TXT, Markdown or CSV. Up to 4 MB per file. Originals stay private. Only reviewed text is published for caller questions.</p>'+
          '<p data-hospital-output role="status"></p><button class="button primary" type="submit">Upload for review</button></form>');
      }
      if(feed==="hospital-file"){
        const generation=++editorGeneration;
        show("Review hospital data",'<p role="status">Loading source…</p>');
        const doc=await api(route("knowledge_detail",{id:target}));
        if(generation===editorGeneration && modal.open) hospitalDocument(doc);
      }
      if(feed==="hospital-test"){
        show("Test a hospital question",'<form class="staff-form" data-feed-form="hospital-test">'+
          input("question","","text","required maxlength=320")+
          select("language",locales.map(l=>[l,l]),"en-IN")+
          '<button class="button primary" type="submit">Find published answer</button><p data-hospital-output role="status"></p></form>');
      }

      if(feed==="check-gmail"){
        const status=button.parentElement.querySelector("[data-gmail-status]");
        button.disabled=true;
        try {
          const result=await post("check_report_gmail",{});
          status.textContent=result.connected ? "Gmail connected as sahaycoord@gmail.com." :
            result.configured ? "Reconnect the Gmail sender in Google." : "Add the Gmail authorization secret in Supabase.";
        } finally { if(button.isConnected) button.disabled=false; }
      }
      if(feed==="report-pickup") await openPickup(target,entity);
      if(feed==="demo-preference"){
        button.disabled=true;
        try {
          const preferences=await post("demo_preference",{patient_code:target,channel:entity,enabled:version==="1"});
          if(button.isConnected) showDemoPreferences(target,preferences);
        } finally {if(button.isConnected) button.disabled=false;}
      }
      if(feed==="review-upload"){
        const generation=++editorGeneration;
        const patient=await record("patient",entity);
        if(generation!==editorGeneration || !modal.open) return;
        const uploaded=patient.uploads.find(item=>item.id===target && !item.staged);
        if(!uploaded) throw new Error("This upload no longer needs review.");
        reviewUpload(uploaded,patient);
      }
      if(feed==="discard"){await post("discard",{id:target});await reload();showFeed();}
      if(feed==="withdraw"){
        show("Withdraw report",'<p>This version will be removed from the released reports.</p>'+
          '<form class="staff-form" data-feed-form="withdraw" data-target="'+esc(target)+'" data-version="'+esc(version)+
          '"><button class="button primary" type="submit">Withdraw report</button></form>');
      }
    } catch(error){fail(error);}
  });
  modal.addEventListener("change",async(event)=>{
    const {name,value,form}=event.target;
    if(!form) return;
    if(name==="kind" && form.dataset.feedForm==="journey-entry"){
      const status=form.querySelector("[data-journey-status]");
      status.hidden=!["condition","care_task"].includes(value);
      form.elements.status.innerHTML=options(
        value==="care_task"?[["open","Open"],["closed","Done"]]:[["open","Active"],["closed","Resolved"]],"open");
    }
    if(name==="action"){
      form.querySelector("[data-move]").hidden=value!=="move";
      form.querySelector("[data-swap]").hidden=value!=="swap";
    }
    if(name==="schedule_date"){
      const slots=form.elements.slot_code;
      slots.innerHTML=options([["",value?"Loading available slots…":"Choose a schedule date first"]],"");
      if (form.elements.confirmed) form.elements.confirmed.checked=false;
      if(!value) return;
      try {
        const result=await api("/hospital?date="+encode(value));
        if(!form.isConnected || form.elements.schedule_date.value!==value) return;
        slots.innerHTML=options([["","Select an available slot"],...result.schedule.filter(s=>s.status==="available")
          .map(s=>[s.slot_code,indiaTime(s.starts_at).replace("T"," ")+" · "+displayName(s.doctor)])],"");
      } catch(error){fail(error);}
    }
    if(name==="slot_code" && form.elements.confirmed) form.elements.confirmed.checked=false;
  });
  modal.addEventListener("submit",async(event)=>{
    event.preventDefault();
    const formEl=event.target;
    const {feedForm,entity,target,version}=formEl.dataset;
    const fields=new FormData(formEl);
    const button=event.submitter;
    if(button) button.disabled=true;
    try {
      if(feedForm==="book-follow-up"){
        const container=formEl.closest("[data-patient-journey]");
        if(!fields.get("slot_code")) throw new Error("Select an available slot.");
        const receipt=await post("book_follow_up",{patient_code:target,request_id:formEl.dataset.id,
          visit_kind:fields.get("visit_kind"),slot_code:fields.get("slot_code"),confirmed:fields.has("confirmed")});
        if(formEl.isConnected){
          formEl.querySelectorAll("input, select, button").forEach(control=>control.disabled=true);
          const journey=await journeyEndpoint(target);
          if(container?.isConnected) container.innerHTML=renderPatientJourney(target,journey,container.dataset.voiceNote);
        }
        await refreshHospital();
        toast("Booked "+indiaTime(receipt.starts_at).replace("T"," ")+" IST · "+displayName(receipt.doctor)+" · "+receipt.appointment_code);
      } else if(feedForm==="journey-entry"){
        const container=formEl.closest("[data-patient-journey]");
        const values=Object.fromEntries(fields);
        await post("patient_journey_save",{...values,patient_code:target,id:formEl.dataset.id,version:Number(version),
          status:["condition","care_task"].includes(values.kind)?values.status:null});
        const journey=await journeyEndpoint(target);
        if(container?.isConnected) container.innerHTML=renderPatientJourney(target,journey,container.dataset.voiceNote);
        toast("Patient record updated.");
      } else if(feedForm==="hospital-upload"){
        const output=formEl.querySelector("[data-hospital-output]");
        const accepted=[], rejected=[];
        for(const file of fields.getAll("file")){
          const payload=new FormData();
          payload.append("file",file);
          output.textContent="Uploading "+file.name+"…";
          try {
            accepted.push(await api("/edit/knowledge_upload",{method:"POST",body:payload}));
          } catch(error) { rejected.push(file.name+": "+error.message); }
        }
        await refreshHospitalData();
        if(formEl.isConnected && accepted.length===1 && !rejected.length) {
          hospitalDocument(accepted[0]);
        } else if(formEl.isConnected) {
          formEl.reset();
          output.textContent=accepted.length+" file(s) ready for review. "+rejected.join(" ");
        }
      } else if(feedForm==="hospital-publish" || feedForm==="hospital-unpublish"){
        const publish=feedForm==="hospital-publish";
        const payload={id:target,version:Number(version)};
        if(publish) Object.assign(payload,{title:fields.get("title"),text:fields.get("text"),
          language:fields.get("language"),confirmed:fields.get("confirmed")==="on"});
        const updated=await post(publish ? "knowledge_publish" : "knowledge_unpublish",payload);
        await refreshHospitalData();
        if(formEl.isConnected) hospitalDocument(updated);
        toast(publish ? "Hospital text published for Sahay." : "Hospital text unpublished.");
      } else if(feedForm==="hospital-test"){
        const result=await post("knowledge_test",Object.fromEntries(fields));
        if(formEl.isConnected) formEl.querySelector("[data-hospital-output]").textContent=result.content ?
          result.content+" Source: "+result.source.title+" (version "+result.source.version+")." : "No clear answer in published files.";
      } else if(feedForm==="stage"){
        const kind=entity;
        const patch=Object.fromEntries(fields);
        let reason="";
        if(kind==="patient") for(const name of ["phone_e164","email"]) patch[name]=patch[name]||null;
        if(kind==="doctor"){
          patch.languages=patch.languages.split(",").map(l=>l.trim()).filter(Boolean);
          patch.consultation_minutes=Number(patch.consultation_minutes);
        }
        if(kind==="slot"){
          for(const name of ["starts_at","ends_at"]) patch[name]+=":00+05:30";
          patch.is_open=patch.is_open==="true";
        }
        if(kind==="knowledge") patch.active=patch.active==="true";
        if(kind==="appointment"){
          reason=patch.reason;
          if(patch.action==="swap"){
            if(!patch.other) throw new Error("Choose the second appointment.");
            const other=await record("appointment",patch.other);
            await post("stage",{entity:"swap",target,base_version:Number(version),reason,
              patch:{other:patch.other,other_version:other.version}});
            modal.close();await reload();toast("Swap draft saved.");return;
          }
          if(patch.action==="move" && !patch.slot_code) throw new Error("Choose an available slot.");
          delete patch.other; delete patch.reason; delete patch.schedule_date;
        }
        await post("stage",{entity:kind,target,base_version:Number(version),patch,reason});
        modal.close(); await reload();toast("Draft saved.");
      } else if(feedForm==="publish"){
        const ids=fields.getAll("ids").sort();
        if(!ids.length) throw new Error("Select a draft to publish.");
        const selection=ids.join(",");
        if(requestKey?.selection!==selection) requestKey={selection,key:crypto.randomUUID()};
        const result=await post("publish",{ids,request_key:requestKey.key});
        requestKey=null;
        modal.close();await reload();await refreshHospital();toast("Revision "+result.revision+" published.");
      } else if(feedForm==="upload"){
        const data=new FormData();data.append("patient_code",target);data.append("file",fields.get("file"));
        const uploaded=await api("/edit/upload",{method:"POST",body:data});
        const patient=await record("patient",target);
        if(formEl.isConnected) reviewUpload(uploaded,patient);
      } else if(feedForm==="report"){
        const selected=fields.get("report");
        const code=selected||"RPT-"+crypto.randomUUID().slice(0,8).toUpperCase();
        const base=selected ? await record("report",code) : {version:0};
        await post("stage",{entity:"report",target:code,base_version:base.version,
          patch:{upload_id:target,title:fields.get("title"),summary_for_voice:fields.get("summary_for_voice")}});
        modal.close();await reload();toast("Report approved and staged.");
      } else if(feedForm==="withdraw"){
        await post("withdraw",{target,base_version:Number(version)});
        modal.close();await refreshHospital();toast("Report withdrawn.");
      } else if(feedForm==="pickup"){
        if(!fields.get("report")) throw new Error("Choose a released report.");
        const result=await post("issue_report_pickup",{target,report:fields.get("report"),release_verified:fields.has("release_verified")});
        if(formEl.isConnected) show("One-time report pickup code",'<p>Share this code privately with the verified recipient. It expires in 15 minutes.</p>'+
          '<label class="staff-field"><span>Pickup code</span><input readonly value="'+esc(result.code)+'" aria-label="Pickup code"></label>'+
          '<a class="button" target="_blank" rel="noopener" href="/report-pickup">Open pickup page</a>');
        await refreshReportRequests();
      } else if(feedForm==="appointment-email"){
        const settings=await post("update_appointment_email",{patient_code:target,
          enabled:formEl.dataset.enable==="true",verified:fields.has("verified")});
        if(formEl.isConnected) showAppointmentEmail(target,settings);
      } else if(feedForm==="report-email"){
        const preferences=await post("update_report_email",{target,email:fields.get("email"),
          enabled:formEl.dataset.enable==="true",verified:formEl.dataset.enable==="true"});
        if(formEl.isConnected) showReportEmail(target,preferences);
      }
    } catch(error){fail(error);}
    finally {if(button?.isConnected)button.disabled=false;}
  });
  const pickupButton=(reference,target)=>'<button type="button" class="button compact" data-feed="report-pickup" data-entity="'+
    esc(target)+'" data-target="'+esc(reference)+'">Issue pickup code</button>';
  return {
    editButton, hospitalData, reloadHospitalData, refreshPatientVisits,
    pickupButton,
    reload,
    knowledge:()=>'<section class="staff-knowledge"><button class="button primary" data-feed="edit" data-entity="knowledge" data-target="KB-'+
      crypto.randomUUID().slice(0,8).toUpperCase()+'">Add guidance</button><ul class="staff-items">'+(summary?.knowledge.map(k=>
      '<li><div><strong>'+esc(k.title)+'</strong><small>'+esc(k.language+" · "+k.effective_from+" · Rev "+k.version)+'</small></div>'+
        editButton("knowledge",k.code)+'</li>').join("")||'<li>No published guidance.</li>')+'</ul></section>',
  };
}
