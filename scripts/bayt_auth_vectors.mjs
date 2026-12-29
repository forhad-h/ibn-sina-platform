// Token cases from bayt-al-hikma's shared /auth module, for tests/test_bayt_auth.py: mints access tokens with the
// module's own test issuer (bayt-al-hikma/auth/testing), records what the module's verifier says about each, and
// writes the cases, the issuer's public keys and those verdicts to a JSON file. Ibn Sina's Python check must reach
// the same verdict (accepted with the same user and roles, or refused for the same reason).
//   node vendor/bayt-node/bayt_auth_vectors.mjs /tmp/bayt-auth.json   (after scripts/fetch_bayt.sh --node)
import { writeFileSync } from "node:fs";
import { AuthError } from "bayt-al-hikma/auth";
import { createTestIssuer } from "bayt-al-hikma/auth/testing";

const out = process.argv[2];
if (!out) throw new Error("usage: bayt_auth_vectors.mjs OUT.json");
const ISSUER = "http://oidc.test/realms/ibn-sina";
const AUDIENCE = "ibn-sina-api";
const issuer = await createTestIssuer(ISSUER, AUDIENCE);
const other = await createTestIssuer("http://evil.test/realms/ibn-sina", AUDIENCE);
const verifier = issuer.verifier(AUDIENCE);

const tamper = (token) => {
  const [h, p, s] = token.split(".");
  const body = { ...JSON.parse(Buffer.from(p, "base64url").toString()), preferred_username: "someone-else" };
  return `${h}.${Buffer.from(JSON.stringify(body)).toString("base64url")}.${s}`;
};

const cases = [
  ["keycloak analyst", issuer.token({ username: "ana", roles: ["analyst", "clearance-secret"] })],
  ["client roles", issuer.token({ username: "rev", roles: ["viewer"],
    extra: { resource_access: { [AUDIENCE]: { roles: ["reviewer"] }, other: { roles: ["admin"] } } } })],
  ["roles and groups claims", issuer.token({ username: "eve", roles: [], extra: { roles: "analyst", groups: ["viewer", " "] } })],
  ["no username", issuer.token({ sub: "u-42", extra: { preferred_username: undefined } })],
  ["expired", issuer.token({ ttlSec: -60 })],
  ["wrong audience", issuer.token({ audience: "someone-elses-api" })],
  ["ID token", issuer.token({ extra: { typ: "ID" } })],
  ["refresh token", issuer.token({ extra: { typ: "Refresh" } })],
  ["tampered", issuer.token().then(tamper)],
  ["other issuer", other.token()],
  ["missing", Promise.resolve("")],
];

const results = [];
for (const [name, pending] of cases) {
  const token = await pending;
  let verdict;
  try {
    const id = await verifier.verify(token);
    verdict = { ok: true, username: id.username, roles: [...id.roles].sort() };
  } catch (err) {
    if (!(err instanceof AuthError)) throw err;
    verdict = { ok: false, code: err.code };
  }
  results.push({ name, token, bayt: verdict });
}
writeFileSync(out, JSON.stringify({ issuer: ISSUER, audience: AUDIENCE, jwks: issuer.jwks, cases: results }, null, 2));
console.log(`${results.length} token cases from bayt-al-hikma's /auth written to ${out}`);
for (const r of results) console.log(`  ${r.name}: ${r.bayt.ok ? "accepted" : `refused (${r.bayt.code})`}`);
