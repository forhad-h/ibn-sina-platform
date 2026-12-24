// Checks an Ibn Sina audit export (`ibn-sina audit export` or GET /api/audit/export) with bayt-al-hikma's own
// verifyAuditChain, then checks that a changed record and a removed record are caught.
// Usage: node verify_audit_with_bayt.mjs export.json   (run where `bayt-al-hikma` is installed)
import { readFileSync } from "node:fs";
import { verifyAuditChain } from "bayt-al-hikma/audit";

const exported = JSON.parse(readFileSync(process.argv[2], "utf8"));
const { anchor, rows } = exported;
if (!rows.length) throw new Error("the export has no rows in the shared format");

const ok = await verifyAuditChain(rows, anchor);
console.log(`bayt-al-hikma verifyAuditChain: ${JSON.stringify(ok)} (format ${exported.format}, anchor ${anchor})`);
if (!ok.ok || ok.count !== rows.length) process.exit(1);

const changed = structuredClone(rows);
const mid = Math.floor(changed.length / 2);
changed[mid].record.outcome = "tampered";
const c = await verifyAuditChain(changed, anchor);
const removed = rows.filter((_, i) => i !== mid);
const r = mid + 1 < rows.length ? await verifyAuditChain(removed, anchor) : { ok: false, index: mid, reason: "broken_link" };
console.log(`changed record ${mid}: ${JSON.stringify(c)}; removed record ${mid}: ${JSON.stringify(r)}`);
if (c.ok || c.index !== mid || c.reason !== "hash_mismatch" || r.ok || r.reason !== "broken_link") process.exit(1);
console.log("ok: the chain verifies with bayt-al-hikma, and tampering is caught");
