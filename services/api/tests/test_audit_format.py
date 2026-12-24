"""Ibn Sina's audit chain uses bayt-al-hikma's /audit format: the same canonical JSON and hash, byte for byte.

The vectors in fixtures/bayt_audit_vectors.jsonl were produced by bayt-al-hikma 0.11.0's own canonicalJson and
auditHash (Node). CI also has bayt-al-hikma's verifyAuditChain check a chain exported from a running server.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ibn_sina.security.audit import GENESIS, AuditLog, MemoryAuditStore, canonical_json, chain_hash, legacy_hash

CASES = [
    {"a": 1.0, "b": 0.1, "c": 1e21, "d": 1e-7, "e": 123456789012345680000.0, "f": -0.000001, "g": 1.5e300,
     "h": 2.5, "i": -3, "j": 0.30000000000000004, "k": 1e20, "l": 5e-324, "m": 123e-20},
    {"z": "naïve ✓ \u0007 \n \t \"q\" \\ / \u2028", "a": [None, True, False, {"y": 2, "x": 1}], "m": {}},
    {"seq": 1, "at": "2026-12-24T01:00:00.000+00:00", "actor": {"user": "ana", "roles": ["analyst"]},
     "action": "ai.chat", "target": None, "outcome": "ok", "details": {"score": 0.875, "n": 3}},
]
VECTORS = [json.loads(line) for line in (Path(__file__).parent / "fixtures" / "bayt_audit_vectors.jsonl").open()]


@pytest.mark.parametrize("case,vector", list(zip(CASES, VECTORS, strict=True)))
def test_canonical_json_and_hash_match_bayt_al_hikma(case, vector):
    assert canonical_json(case) == vector["canonical"]
    assert chain_hash(None, case) == vector["hash"]
    assert chain_hash("ab" * 32, case) == vector["chained"]


def test_records_chain_in_the_shared_format_and_export_for_verify_audit_chain():
    log = AuditLog(MemoryAuditStore())
    for i in range(3):
        log.record("test", str(i), details={"n": i, "score": i / 4})
    recs = log.records()
    assert recs[0]["prev"] is None and recs[1]["prev"] == recs[0]["hash"]
    assert recs[1]["hash"] == chain_hash(recs[0]["hash"], recs[1])
    assert log.verify()["ok"] and log.verify()["earlier_format_records"] == 0
    out = log.export_chain()
    assert out["anchor"] is None and len(out["rows"]) == 3
    assert set(out["rows"][0]) == {"prevHash", "hash", "record"} and "prev" not in out["rows"][0]["record"]


def test_chains_begun_in_the_earlier_format_still_verify():
    store = MemoryAuditStore()
    prev = GENESIS
    for seq in (1, 2):  # written by an earlier version: hash over the whole record, prev included
        rec = {"seq": seq, "at": "2026-12-20T00:00:00+00:00", "actor": {"user": "ana"}, "action": "old",
               "target": None, "outcome": "ok", "details": {}, "prev": prev}
        rec["hash"] = prev = legacy_hash(rec)
        store._records.append(rec)
    log = AuditLog(store)
    log.record("new")
    result = log.verify()
    assert result["ok"] and result["records"] == 3 and result["earlier_format_records"] == 2
    out = log.export_chain()
    assert out["anchor"] == store._records[1]["hash"] and len(out["rows"]) == 1
    # once the shared format starts, an earlier-format record can't follow
    rec = {"seq": 4, "at": "x", "actor": {"user": "m"}, "action": "old", "target": None, "outcome": "ok",
           "details": {}, "prev": store._records[-1]["hash"]}
    rec["hash"] = legacy_hash(rec)
    store._records.append(rec)
    assert log.verify()["broken_at"] == 4
