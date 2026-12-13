const sender = "sahaycoord@gmail.com";
const mailbox = /^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+$/i;
const gmailSendScope = "https://www.googleapis.com/auth/gmail.send";

function base64(bytes) {
  let binary = "";
  for (let offset = 0; offset < bytes.length; offset += 8192) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 8192));
  }
  return btoa(binary);
}

function makeMessageBytes(recipient, attachment, jobId) {
  const boundary = `sahay_${jobId}`;
  const wrapped = base64(attachment).match(/.{1,76}/g).join("\r\n");
  return new TextEncoder().encode([
    `From: Sahay <${sender}>`,
    `To: ${recipient}`,
    "Subject: Your Milton Hospital report",
    `Message-ID: <sahay-demo-${jobId}@gmail.com>`,
    "MIME-Version: 1.0",
    `Content-Type: multipart/mixed; boundary="${boundary}"`,
    "", `--${boundary}`, "Content-Type: text/plain; charset=utf-8", "",
    "Your requested Milton Hospital demo report is attached.", "",
    `--${boundary}`, "Content-Type: application/pdf", "Content-Transfer-Encoding: base64",
    'Content-Disposition: attachment; filename="milton-hospital-blood-report.pdf"',
    "", wrapped, `--${boundary}--`, "",
  ].join("\r\n"));
}

export function makeGmailReportSender(config, fetchImpl = fetch) {
  if (!config?.client_id || !config.client_secret || !config.refresh_token) return null;
  let cached;
  let refreshing;

  async function refresh() {
    const response = await fetchImpl("https://oauth2.googleapis.com/token", {
      method: "POST", signal: AbortSignal.timeout(3000),
      body: new URLSearchParams({grant_type:"refresh_token",client_id:config.client_id,
        client_secret:config.client_secret,refresh_token:config.refresh_token}),
    });
    if (!response.ok) return null;
    const token = await response.json();
    if (typeof token?.access_token !== "string" || !token.access_token ||
        (typeof token.scope === "string" && !token.scope.split(/\s+/).includes(gmailSendScope))) return null;
    const userInfo = await fetchImpl("https://openidconnect.googleapis.com/v1/userinfo", {
      headers: {Authorization:`Bearer ${token.access_token}`}, signal: AbortSignal.timeout(3000),
    });
    if (!userInfo.ok) return null;
    const profile = await userInfo.json();
    if (profile?.email_verified !== true || profile.email?.toLowerCase() !== sender) return null;
    cached = {token:token.access_token, until:Date.now() + Math.max(Number(token.expires_in) - 60, 0) * 1000};
    return cached.token;
  }

  function accessToken() {
    if (cached?.until > Date.now()) return Promise.resolve(cached.token);
    if (!refreshing) refreshing = refresh().catch(() => null).finally(() => { refreshing = undefined; });
    return refreshing;
  }

  async function sendMessage(message) {
    const token = await accessToken();
    if (!token) return {state:"rejected"};
    const raw = base64(message).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
    try {
      const response = await fetchImpl("https://gmail.googleapis.com/gmail/v1/users/me/messages/send", {
        method:"POST", signal:AbortSignal.timeout(4000),
        headers:{Authorization:`Bearer ${token}`,"Content-Type":"application/json"}, body:JSON.stringify({raw}),
      });
      if (response.status === 401) cached = undefined;
      if (!response.ok) return {state:response.status >= 500 ? "unconfirmed" : "rejected"};
      const result = await response.json();
      return typeof result?.id === "string" && result.id ? {state:"accepted", receipt:result.id} : {state:"unconfirmed"};
    } catch {
      return {state:"unconfirmed"};
    }
  }

  return {
    check: async () => Boolean(await accessToken()),
    async sendPdf({recipient, attachment, jobId}) {
      if (typeof recipient !== "string" || !mailbox.test(recipient) ||
          !/^[0-9a-f-]{36}$/i.test(jobId) || !(attachment instanceof Uint8Array) || !attachment.length) {
        return {state:"rejected"};
      }
      return sendMessage(makeMessageBytes(recipient, attachment, jobId));
    },
    async sendAppointment(job) {
      const { email, id, event_type, starts_at, reference, doctor, department } = job;
      const reminder = event_type === "appointment_reminder";
      const date = new Date(starts_at);
      if (typeof email !== "string" || !mailbox.test(email) || !/^[a-f0-9-]{36}$/i.test(id) ||
          (!reminder && !["appointment_confirmation", "appointment_confirmation_resend"].includes(event_type)) || !Number.isFinite(date.valueOf())) {
        return {state:"rejected"};
      }
      const local = new Intl.DateTimeFormat("en-IN", {
        timeZone:"Asia/Kolkata", dateStyle:"long", timeStyle:"short",
      }).format(date);
      const subject = reminder ? "Milton Hospital appointment reminder" : "Milton Hospital appointment confirmed";
      const lines = [
        reminder ? "This is your Milton Hospital appointment reminder." : "Your Milton Hospital appointment is confirmed.",
        "", `When: ${local} IST`, `Doctor: ${doctor}`, `Department: ${department}`,
        `Booking reference: ${reference}`, "", "This is a synthetic appointment for the Sahay demonstration.",
      ];
      const content = base64(new TextEncoder().encode(lines.join("\r\n"))).match(/.{1,76}/g).join("\r\n");
      const mail = [
        `From: Sahay <${sender}>`, `To: ${email}`, `Subject: ${subject}`,
        `Message-ID: <sahay-demo-${id}@gmail.com>`, "MIME-Version: 1.0",
        "Content-Type: text/plain; charset=utf-8", "Content-Transfer-Encoding: base64", "", content, "",
      ].join("\r\n");
      return sendMessage(new TextEncoder().encode(mail));
    },
  };
}
