export function publicPickupUrl(value) {
  if (!value) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password || url.search || url.hash ||
        !/^[a-z0-9-]+(?:\.[a-z0-9-]+)+$/i.test(url.hostname) ||
        /^[0-9.]+$/.test(url.hostname) || url.hostname.endsWith(".localhost")) return null;
    return url;
  } catch {
    return null;
  }
}

export function newPickupCode() {
  return Array.from(crypto.getRandomValues(new Uint8Array(20)), byte => byte.toString(16).padStart(2, "0")).join("");
}

export async function sendReportEmail({apiKey, from, pickupUrl, recipient, code, requestKey, fetchImpl = fetch}) {
  let response;
  try {
    response = await fetchImpl("https://api.resend.com/emails", {
      method: "POST", signal: AbortSignal.timeout(3000),
      headers: {Authorization: `Bearer ${apiKey}`, "Content-Type": "application/json", "Idempotency-Key": requestKey},
      body: JSON.stringify({
        from, to: [recipient], subject: "Your Milton Hospital report pickup instructions",
        text: `You requested a document from Milton Hospital reception.\n\nOpen ${pickupUrl} and enter this one-time code:\n${code}\n\nThis code expires 15 minutes after it was issued. Keep it private. If you did not request this message, you can disregard it.`,
      }),
    });
    if (!response.ok) return {state: response.status === 409 || response.status === 429 || response.status >= 500 ? "unconfirmed" : "rejected"};
    const result = await response.json();
    return typeof result?.id === "string" && result.id.length ? {state: "accepted", receipt: result.id} : {state: "unconfirmed"};
  } catch {
    return {state: "unconfirmed"};
  }
}
