import assert from "node:assert/strict";
import {test} from "node:test";
import {makeVoiceGateway} from "../supabase/functions/sahay-voice/handler.mjs";

const base = "https://database.example/functions/v1/sahay-voice/";
const snapshot = "1".repeat(32);
const commit = {request_id:"10000000-1111-4222-8333-123456789abc", snapshot, confirmation:"DELETE ALL"};

function harness({busy = false} = {}) {
  const calls = [];
  const handle = makeVoiceGateway({
    supabaseUrl:base,
    serverKey:"test-only",
    fetchImpl:async (input, init) => {
      const rpc = new URL(input).pathname.split("sahay_twin_").at(-1);
      const payload = JSON.parse(init.body);
      calls.push({rpc,payload});
      if (rpc === "voice_authorize") return Response.json(true);
      if (rpc === "staff_authorize") return Response.json("demo-supervisor");
      if (rpc === "staff_clear_appointments" && !payload.p_request) return Response.json({count:3,snapshot});
      if (rpc === "staff_clear_appointments" && busy) {
        return Response.json({code:"55P03",message:"appointment_reset_busy"},{status:409});
      }
      if (rpc === "staff_clear_appointments") return Response.json({deleted_count:3});
      throw new Error("Unexpected RPC");
    },
  });
  return {
    calls,
    run(body, staff = true) {
      const headers = {Authorization:"Bearer "+"a".repeat(64),"Content-Type":"application/json"};
      if (staff) headers["X-Sahay-Staff"] = "b".repeat(64);
      return handle(new Request(base+"staff-clear_appointments",{method:"POST",headers,body:JSON.stringify(body)}));
    },
  };
}

test("reset requires a staff credential and a deliberate confirmation", async () => {
  const h = harness();
  assert.equal((await h.run(commit,false)).status,403);
  assert.equal((await h.run({...commit,confirmation:"delete all"})).status,400);
  assert.equal(h.calls.some(call=>call.rpc==="staff_clear_appointments"),false);
});

test("preview is read-only and commit forwards the exact reviewed snapshot and request key", async () => {
  const h = harness();
  assert.deepEqual(await (await h.run({})).json(),{count:3,snapshot});
  assert.deepEqual(h.calls.at(-1).payload,{p_actor:"demo-supervisor"});
  assert.deepEqual(await (await h.run(commit)).json(),{deleted_count:3});
  assert.deepEqual(h.calls.at(-1).payload,{p_actor:"demo-supervisor",p_request:commit.request_id,p_snapshot:snapshot});
});

test("an in-progress booking returns a retryable conflict", async () => {
  const h = harness({busy:true});
  const reply = await h.run(commit);
  assert.equal(reply.status,409);
  assert.match((await reply.json()).detail,/in progress/);
});
