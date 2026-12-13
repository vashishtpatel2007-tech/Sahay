import { makeVoiceGateway } from "./handler.mjs";

const serverKey = JSON.parse(Deno.env.get("SUPABASE_SECRET_KEYS") ?? "{}").default
  ?? Deno.env.get("SUPABASE_SERVICE_ROLE_KEY");
let gmailOAuth;
try {
  gmailOAuth = JSON.parse(Deno.env.get("SAHAY_GMAIL_OAUTH") ?? "null");
} catch {
  // A malformed optional secret should leave the front desk and Resend available.
}
Deno.serve(makeVoiceGateway({
  supabaseUrl: Deno.env.get("SUPABASE_URL"), serverKey, gmailOAuth,
  reportEmail: {
    apiKey: Deno.env.get("RESEND_API_KEY"), from: Deno.env.get("SAHAY_REPORT_FROM"),
    pickupUrl: Deno.env.get("SAHAY_REPORT_PICKUP_URL"),
  },
}));
