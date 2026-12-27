// The vectors, run through the Standard Webhooks reference library for JavaScript.
// How to run it, and the last result: docs/adr/0074-standard-webhooks.md.

import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const { Webhook, WebhookVerificationError } = createRequire(
  join(process.cwd(), "here.js"),
)("standardwebhooks");
const vectors = JSON.parse(
  readFileSync(new URL("vectors.json", import.meta.url), "utf8"),
);
const signed = Object.fromEntries(
  vectors.signed.map(({ name, headers }) => [name, headers]),
);

let wrong = 0;
for (const received of vectors.received) {
  const seconds = vectors.timestamp + (received.seconds_later ?? 0);
  Date.now = () => seconds * 1000;
  let accepted = true;
  try {
    new Webhook(vectors.secrets[received.secret]).verify(received.body ?? vectors.body, {
      ...signed[received.signed],
      ...received.headers,
    });
  } catch (error) {
    if (!(error instanceof WebhookVerificationError)) throw error;
    accepted = false;
  }
  const right = accepted === received.accepted;
  wrong += right ? 0 : 1;
  console.log(right ? "ok   " : "WRONG", accepted ? "accepted" : "refused ", received.name);
}
console.log(`${vectors.received.length} vectors, ${wrong} wrong`);
process.exitCode = wrong === 0 ? 0 : 1;
