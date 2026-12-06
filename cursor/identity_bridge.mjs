// Server-side bridge. Python talks to the official identity helper on stdin/stdout.
// Token, email, and raw claims never leave this process.

import { createInterface } from "node:readline";
import { getIdentity } from "./identity.js";

const FIELDS = [
  "verified",
  "reason",
  "simulated",
  "sub",
  "kind",
  "name",
  "appVisibility",
  "teamId",
  "teamRole",
  "stage",
  "ownerUserId",
  "ownerTeamId",
];

const input = createInterface({ input: process.stdin, crlfDelay: Infinity });

for await (const line of input) {
  let safe = { verified: false, reason: "checker_error" };
  try {
    const headers = JSON.parse(line);
    const identity = await getIdentity({ headers });
    if (identity && typeof identity === "object") {
      safe = {};
      for (const key of FIELDS) {
        if (identity[key] !== undefined) safe[key] = identity[key];
      }
      safe.verified = identity.verified === true;
      if (!safe.verified) safe.reason = identity.reason || "missing_header";
    }
  } catch {
    safe = { verified: false, reason: "checker_error" };
  }
  process.stdout.write(`${JSON.stringify(safe)}\n`);
}
