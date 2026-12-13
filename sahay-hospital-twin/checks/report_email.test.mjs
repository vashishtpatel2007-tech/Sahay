import assert from "node:assert/strict";
import {test} from "node:test";
import {makeVoiceGateway} from "../supabase/functions/sahay-voice/handler.mjs";

const base = "https://database.example/functions/v1/sahay-voice/";
const pickup = "https://pickup.example/report-pickup.html";
const patientEmail = "recipient@example.invalid";
const pdf = "%PDF-1.4 synthetic report bytes";
const pdfHash = Buffer.from(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(pdf))).toString("hex");
const demoJobId = "10000000-1111-4222-8333-123456789abc";

function harness({configured = true, providerStatus = 200, verified = true, emailAllowed = true, gmail = false,
                  sender = "sahaycoord@gmail.com", fileHash = pdfHash, demo = true} = {}) {
  const calls = [];
  const provider = [];
  let claim;
  let gmailState;
  let consumed = false;
  const handle = makeVoiceGateway({supabaseUrl: base, serverKey: "local-test",
    reportEmail: configured ? {apiKey: "test-key", from: "Sahay <reports@example.invalid>", pickupUrl: pickup} : {},
    gmailOAuth: gmail ? {client_id:"example-client", client_secret:"test", refresh_token:"test"} : null,
    fetchImpl: async (input, init) => {
      const url = new URL(input);
      if (url.hostname === "api.resend.com") {
        provider.push({headers: init.headers, body: JSON.parse(init.body)});
        return Response.json(providerStatus === 200 ? {id: "mail-receipt"} : {}, {status: providerStatus});
      }
      if (url.hostname === "oauth2.googleapis.com") return Response.json({access_token:"access-token",expires_in:3600});
      if (url.hostname === "openidconnect.googleapis.com") return Response.json({email:sender,email_verified:true});
      if (url.hostname === "gmail.googleapis.com") {
        provider.push({headers:init.headers,body:JSON.parse(init.body)});
        return Response.json(providerStatus===200 ? {id:"gmail-receipt"} : {},{status:providerStatus});
      }
      if (url.pathname.startsWith("/storage/")) return new Response(pdf);
      const method = url.pathname.split("sahay_twin_").at(-1);
      const args = JSON.parse(init.body);
      calls.push({method, args});
      switch (method) {
        case "voice_authorize": return Response.json(true);
        case "voice_patient": return Response.json(verified ? {patient_code: "PT-1001", name: "Demo Patient"} : null);
        case "voice_request_report": return Response.json({status: "queued", reference: "RR-TEST"});
        case "gmail_demo_claim": {
          if (!demo) return Response.json({email_status:"not_demo"});
          if (!emailAllowed || gmailState === "sending") return Response.json({email_status:"review"});
          if (gmailState === "accepted") return Response.json({email_status:"already_attachment_accepted"});
          gmailState = "sending";
          return Response.json({email_status:"attach",job_id:demoJobId,destination:patientEmail,
            object_path:"PT-1001/report",file_hash:fileHash});
        }
        case "gmail_demo_finish": {
          assert.equal(args.p_job,demoJobId);
          gmailState=args.p_state;
          return new Response(null,{status:204});
        }
        case "report_email_claim": {
          if (!emailAllowed) return Response.json({email_status: "review"});
          if (claim) return Response.json({email_status: claim.state === "accepted" ? "already_accepted" : "review"});
          claim = {digest: args.p_digest, state: "sending"};
          return Response.json({email_status: "send", destination: patientEmail});
        }
        case "report_email_finish": {
          assert.equal(args.p_digest, claim.digest);
          claim.state = args.p_state;
          return new Response(null, {status: 204});
        }
        case "report_pickup": {
          if (!claim || args.p_digest !== claim.digest || consumed) {
            return Response.json({message: "document_unavailable"}, {status: 404});
          }
          if (args.p_consume) consumed = true;
          return Response.json({object_path: "PT-1001/report", mime_type: "application/pdf", file_name: "report.pdf"});
        }
        default: throw new Error(`Unexpected RPC ${method}`);
      }
    }});
  const voiceRequest = () => handle(new Request(base+"report-requests", {method:"POST",
    headers:{Authorization:`Bearer ${"a".repeat(64)}`, "Content-Type":"application/json"},
    body:JSON.stringify({name:"Demo Patient", date_of_birth:"1970-01-01", category:"blood",
      email_requested:true, email:"untrusted@example.invalid"})}));
  const redeem = (code, origin = new URL(pickup).origin) => handle(new Request(base+"public-report-download", {
    method:"POST", headers:{Origin:origin}, body:new URLSearchParams({code}),
  }));
  return {provider, calls, voiceRequest, redeem};
}

test("verified report email returns an accepted receipt and supports one download", async () => {
  const h = harness();
  let response = await h.voiceRequest();
  assert.equal(response.status, 201);
  assert.deepEqual(await response.json(), {status:"queued", reference:"RR-TEST", email_status:"accepted"});
  assert.equal((await (await h.voiceRequest()).json()).email_status, "already_accepted");
  assert.equal(h.provider.length, 1);
  const [{body, headers}] = h.provider;
  assert.deepEqual(body.to, [patientEmail]);
  assert.match(headers["Idempotency-Key"], /^sahay-report\/[0-9a-f]{64}$/);
  assert(!JSON.stringify(body).includes("Demo Patient") && !JSON.stringify(body).includes("blood"));
  assert(!("attachments" in body));
  const code = body.text.match(/\n([0-9a-f]{40})\n/)[1];
  assert.equal((await h.redeem(code,"https://other.example")).status,404);
  response = await h.redeem(code);
  assert.equal(response.headers.get("content-disposition"), "attachment; filename*=UTF-8''report.pdf");
  assert.equal(await response.text(), pdf);
  assert.equal((await h.redeem(code)).status,404);
});

test("Gmail attaches the approved demo PDF for the verified patient and records the receipt once", async () => {
  const h=harness({gmail:true,configured:false});
  const result = await (await h.voiceRequest()).json();
  assert.equal(result.email_status,"attachment_accepted");
  assert.equal((await (await h.voiceRequest()).json()).email_status,"already_attachment_accepted");
  assert.equal(h.provider.length,1);
  const [{body}]=h.provider;
  const mime=Buffer.from(body.raw,"base64url").toString("utf8");
  assert.match(mime,/From: Sahay <sahaycoord@gmail\.com>/);
  assert(mime.includes(`To: ${patientEmail}\r\n`));
  assert.match(mime,/Subject: Your Milton Hospital report/);
  assert(mime.includes('filename="milton-hospital-blood-report.pdf"'));
  assert(mime.includes(Buffer.from(pdf).toString("base64")));
  assert(!mime.includes("untrusted@example.invalid"));
  assert.equal(h.calls.find(call=>call.method==="gmail_demo_finish").args.p_receipt,"gmail-receipt");
});

test("Gmail blocks a different sender, an unapproved report or mismatched bytes, and an unverified address", async () => {
  for (const options of [{sender:"other@gmail.com"},{fileHash:"wrong"},{emailAllowed:false},{demo:false}]) {
    const h=harness({gmail:true,configured:false,...options});
    assert.equal((await (await h.voiceRequest()).json()).email_status,"review");
    assert.equal(h.provider.length,0);
  }
  const failure=harness({gmail:true,configured:false,providerStatus:503});
  assert.equal((await (await failure.voiceRequest()).json()).email_status,"review");
  assert.equal(failure.calls.find(call=>call.method==="gmail_demo_finish").args.p_state,"unconfirmed");
});

test("provider failures, unverified callers, and missing setup never claim email acceptance", async () => {
  for (const options of [{providerStatus:403},{providerStatus:429},{configured:false},{verified:false},{emailAllowed:false}]) {
    const h = harness(options);
    const response = await h.voiceRequest();
    if (options.verified === false) assert.equal(response.status,403);
    else assert.equal((await response.json()).email_status,"review");
    if (options.configured === false || options.verified === false || options.emailAllowed === false) {
      assert.equal(h.provider.length, 0);
    }
  }
});

test("appointment confirmation, reminder, and resend use the claimed mailbox and record distinct Gmail receipts", async () => {
  const queue = ["appointment_confirmation", "appointment_reminder", "appointment_confirmation_resend"].map((event_type,i)=>({
    id:"10000000-1111-4222-8333-123456789ab"+i, email:patientEmail, event_type,
    starts_at:"2026-12-14T04:40:00Z", reference:"APT-DEMO", doctor:"Dr. Ananya Rao", department:"General Medicine",
  }));
  const deliveries = [];
  const receipts = [];
  const handle = makeVoiceGateway({supabaseUrl:base, serverKey:"test",
    gmailOAuth:{client_id:"example-client",client_secret:"test",refresh_token:"test"},
    fetchImpl:async (input, init)=>{
      const url=new URL(input);
      if(url.hostname==="oauth2.googleapis.com") return Response.json({access_token:"access-token",expires_in:3600});
      if(url.hostname==="openidconnect.googleapis.com") return Response.json({email:"sahaycoord@gmail.com",email_verified:true});
      if(url.hostname==="gmail.googleapis.com"){
        deliveries.push(Buffer.from(JSON.parse(init.body).raw,"base64url").toString("utf8"));
        return Response.json({id:"gmail-"+deliveries.length});
      }
      const method=url.pathname.split("sahay_twin_").at(-1);
      const body=JSON.parse(init.body);
      if(method==="voice_authorize") return Response.json(true);
      if(method==="staff_authorize") return Response.json("Test Supervisor");
      assert.equal(method,"staff_appointment_email");
      if(body.p_operation==="claim_appointment_email") return Response.json(queue.shift()??null);
      assert.equal(body.p_operation,"finish_appointment_email");
      receipts.push(body.p_body);
      return Response.json({recorded:true});
    }});
  const run=()=>handle(new Request(base+"staff-run_appointment_email",{
    method:"POST",headers:{Authorization:"Bearer "+"a".repeat(64),"X-Sahay-Staff":"b".repeat(64)},
    body:JSON.stringify({email:"untrusted@example.invalid"}),
  }));
  assert.equal((await (await run()).json()).processed,true);
  assert.equal((await (await run()).json()).processed,true);
  assert.equal((await (await run()).json()).processed,true);
  assert.equal((await (await run()).json()).processed,false);
  assert.deepEqual(receipts.map(r=>[r.state,r.receipt]), [["accepted","gmail-1"],["accepted","gmail-2"],["accepted","gmail-3"]]);
  assert.notEqual(receipts[0].id,receipts[1].id);
  assert.match(deliveries[0],/Subject: Milton Hospital appointment confirmed/);
  assert.match(deliveries[1],/Subject: Milton Hospital appointment reminder/);
  assert.match(deliveries[2],/Subject: Milton Hospital appointment confirmed/);
  for(const message of deliveries){
    assert(message.includes("To: "+patientEmail));
    assert(!message.includes("untrusted@example.invalid"));
    const text=Buffer.from(message.split("\r\n\r\n")[1],"base64").toString("utf8");
    assert.match(text,/Milton Hospital/);
    assert.match(text,/10:10.*IST/i);
    assert.match(text,/Dr\. Ananya Rao/);
    assert.match(text,/APT-DEMO/);
  }
});
