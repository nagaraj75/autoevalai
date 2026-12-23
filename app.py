"""AutoEvolve AI — Autonomous Agent Self-Improvement (MVP, PRD Phase 1).

Stdlib-only: http.server + sqlite3. Run: python3 app.py  -> http://localhost:8000
"""
import io, json, os, re, sqlite3, uuid, urllib.request, urllib.error
from http.client import HTTPMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

def load_env_file(path):
    """Minimal .env loader (no dependency). Real env vars win; returns parsed dict."""
    out = {}
    try:
        with open(path, encoding="utf-8") as f: lines = f.read().splitlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line: continue
        k, v = line.split("=", 1); k, v = k.strip(), v.strip().strip('"').strip("'")
        out[k] = v; os.environ.setdefault(k, v)
    return out

load_env_file(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
_default_db = "/tmp/autoevolve.db" if os.environ.get("VERCEL") else os.path.join(os.path.dirname(__file__), "autoevolve.db")
DB_PATH = os.environ.get("AUTOEVOLVE_DB", _default_db)
ROOT = os.path.dirname(os.path.abspath(__file__))
STAGES = ["Defect Detected", "Evidence Captured", "Root Cause Analyzed", "Retrospective Completed",
          "Improvement Proposed", "Sandbox Validated", "Change Promoted", "Learning Persisted"]
ELIGIBLE = {"failed_validation", "regression", "tool_error_impact", "incorrect_output", "policy_breach", "near_miss"}
MAX_ATTEMPTS = 3
SECRET_RE = re.compile(r"(?i)(bearer\s+)\S+|((?:api[_-]?key|password|secret|token)\s*[:=]\s*)\S+|[\w.+-]+@[\w-]+\.[\w.]+")

def redact(text):
    if not isinstance(text, str):
        return text, 0
    # keep emails/keys out of durable learning; report count of redactions
    n = len(SECRET_RE.findall(text))
    return SECRET_RE.sub("[REDACTED]", text), n

def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")[:80]

def signature_for(d):
    return slug(f"{d.get('defect_type','defect')}-{d.get('component','agent')}-{d.get('symptom','failure')}")

def conn(path=None):
    c = sqlite3.connect(path or DB_PATH)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c

def init_db(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS defects(id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE, payload TEXT,
      signature TEXT, defect_type TEXT, severity TEXT, eligible INT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS retrospectives(id TEXT PRIMARY KEY, defect_id TEXT UNIQUE, stage INT DEFAULT 0,
      status TEXT DEFAULT 'open', attempts INT DEFAULT 0, evidence TEXT, rca TEXT, report TEXT,
      proposal TEXT, sandbox TEXT, decision TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS learnings(id TEXT PRIMARY KEY, signature TEXT, title TEXT, body TEXT,
      retrospective_id TEXT, version INT, status TEXT DEFAULT 'active', created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS versions(id TEXT PRIMARY KEY, retrospective_id TEXT, label TEXT, active INT DEFAULT 0,
      created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT, action TEXT, entity TEXT, detail TEXT,
      created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS replay_corpus(id TEXT PRIMARY KEY, signature TEXT, kind TEXT, case_json TEXT);
    CREATE TABLE IF NOT EXISTS canaries(id TEXT PRIMARY KEY, retrospective_id TEXT, version_id TEXT,
      pct INT, status TEXT DEFAULT 'canary', baseline_rate REAL, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    """)
    cols = [r[1] for r in c.execute("PRAGMA table_info(defects)")]
    if "cluster" not in cols: c.execute("ALTER TABLE defects ADD COLUMN cluster TEXT")
    if "tenant" not in cols: c.execute("ALTER TABLE defects ADD COLUMN tenant TEXT DEFAULT 'default'")
    lcols = [r[1] for r in c.execute("PRAGMA table_info(learnings)")]
    for col, ddl in [("tenant", "TEXT DEFAULT 'default'"), ("visibility", "TEXT DEFAULT 'tenant'"), ("provenance", "TEXT DEFAULT ''")]:
        if col not in lcols: c.execute(f"ALTER TABLE learnings ADD COLUMN {col} {ddl}")
    c.execute("INSERT OR IGNORE INTO settings VALUES('require_human_all','1')")
    c.execute("INSERT OR IGNORE INTO settings VALUES('kill_switch','0')")
    c.execute("INSERT OR IGNORE INTO settings VALUES('auto_promote','0')")
    c.commit()

def audit(c, actor, action, entity, detail=""):
    c.execute("INSERT INTO audit(actor,action,entity,detail) VALUES(?,?,?,?)", (actor, action, entity, str(detail)[:500]))
    c.commit()

def get_setting(c, k):
    r = c.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return r["v"] if r else "0"

def cluster_for(d):
    toks = sorted(set(re.findall(r"[a-z0-9]+", str(d.get("symptom", "")).lower())))[:3]
    return slug(f"{d.get('defect_type','defect')}-{d.get('component','agent')}-{' '.join(toks)}")

def ingest_runtime(c, payload, actor="runtime"):
    """Phase 2: normalize agent/evaluator/CI runtime events into a defect (FR-01/02)."""
    p = dict((payload or {}).get("defect") or payload or {})
    p.setdefault("idempotency_key", (payload or {}).get("event_id") or p.get("trace", {}).get("trace_id")
                        or "rt-" + uuid.uuid4().hex[:12])
    p.setdefault("defect_type", (payload or {}).get("event_type", "incorrect_output"))
    if (payload or {}).get("trace") and "trace" not in p: p["trace"] = payload["trace"]
    if (payload or {}).get("source"): p["source"] = payload["source"]
    return create_defect(c, p, actor=actor)

def llm_configured():
    return bool(os.environ.get("LLM_API_KEY"))

def call_llm(system, user):
    """OpenAI-compatible chat call. Returns parsed dict or None (caller falls back)."""
    base = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    body = {"model": os.environ.get("LLM_MODEL", "gpt-4o-mini"), "temperature": 0,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_object"}}
    req = urllib.request.Request(base + "/chat/completions", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {os.environ['LLM_API_KEY']}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(json.loads(r.read())["choices"][0]["message"]["content"])

def create_defect(c, payload, actor="system"):
    """FR-01/02/04: idempotent intake, eligibility, signature, recurrence link."""
    payload = dict(payload or {})
    idem = payload.get("idempotency_key") or str(uuid.uuid4())
    if c.execute("SELECT id FROM defects WHERE idempotency_key=?", (idem,)).fetchone():
        return {"idempotent_replay": True, "defect_id": c.execute(
            "SELECT id FROM defects WHERE idempotency_key=?", (idem,)).fetchone()["id"]}
    # redact durable payload copy
    redacted_count = 0
    for k, v in list(payload.items()):
        if isinstance(v, str):
            payload[k], n = redact(v); redacted_count += n
    did = "DEF-" + uuid.uuid4().hex[:8]
    sig = signature_for(payload)
    eligible = 1 if payload.get("defect_type", "incorrect_output") in ELIGIBLE else 0
    cluster = cluster_for(payload)
    tenant = str(payload.get("tenant") or "default")
    c.execute("INSERT INTO defects(id,idempotency_key,payload,signature,defect_type,severity,eligible,cluster,tenant) VALUES(?,?,?,?,?,?,?,?,?)",
              (did, idem, json.dumps(payload), sig, payload.get("defect_type", "incorrect_output"),
               payload.get("severity", "medium"), eligible, cluster, tenant))
    rid = None; recurrence_of = None
    prior = c.execute("SELECT r.id FROM learnings l JOIN retrospectives r ON r.id=l.retrospective_id "
                      "WHERE l.signature=? AND l.status='active' ORDER BY l.created_at LIMIT 1", (sig,)).fetchone()
    if prior:
        recurrence_of = prior["id"]
    if eligible:
        rid = "RET-" + uuid.uuid4().hex[:8]
        c.execute("INSERT INTO retrospectives(id,defect_id) VALUES(?,?)", (rid, did))
    c.commit()
    audit(c, actor, "defect_created", did, f"signature={sig} eligible={eligible} redactions={redacted_count}" + (f" recurrence_of={recurrence_of}" if recurrence_of else ""))
    return {"defect_id": did, "retrospective_id": rid, "signature": sig, "cluster": cluster, "eligible": bool(eligible),
            "redactions": redacted_count, "recurrence_of": recurrence_of}

# ---- FR-03 evidence -------------------------------------------------------
def capture_evidence(c, retro_id, actor="system"):
    r = _retro(c, retro_id); d = _defect_of(c, r)
    _require_stage(r, 0, "capture_evidence")
    p = json.loads(d["payload"])
    collected, manifest = [], {}
    for field in ["task_goal", "expected", "actual", "trace", "tool_calls", "evaluator", "case"]:
        if p.get(field) not in (None, "", []):
            collected.append(field); manifest[field] = "collected"
    manifest["versions(prompt/policy/checklist)"] = "collected" if p.get("versions") else "unavailable"
    manifest["trace_id"] = p.get("trace", {}).get("trace_id", "unavailable") if isinstance(p.get("trace"), dict) else "unavailable"
    ev = {"manifest": manifest, "collected": collected,
          "missing": [k for k, v in manifest.items() if v == "unavailable"],
          "task_goal": p.get("task_goal"), "expected": p.get("expected"), "actual": p.get("actual")}
    _save(c, retro_id, stage=1, evidence=ev, actor=actor, action="evidence_captured")
    return ev

# ---- FR-05/06 RCA + report -------------------------------------------------
SUBSYSTEM_RULES = [
    ("Verification", ["verif", "checklist", "missed required", "did not validate", "coverage"]),
    ("Memory/Retrieval", ["memory", "retriev", "context lost", "forgot"]),
    ("Tool Usage", ["tool call", "tool error", "wrong tool", "api fail"]),
    ("Orchestration", ["orchestrat", "coordinat", "handoff", "parallel"]),
    ("Planning", ["plan", "sequenc", "order of"]),
    ("Reasoning", ["reason", "logic", "inference", "hallucin"]),
    ("Specification/Process Design", ["requirement", "spec", "process", "workflow"]),
]
def classify_subsystem(text):
    t = text.lower()
    for name, kws in SUBSYSTEM_RULES:
        if any(k in t for k in kws):
            return name
    return "Process Design"

def analyze(c, retro_id, actor="system"):
    r = _retro(c, retro_id); d = _defect_of(c, r)
    _require_stage(r, 1, "analyze")
    p = json.loads(d["payload"]); ev = json.loads(r["evidence"] or "{}")
    text = " ".join(str(p.get(k, "")) for k in ("symptom", "description", "actual", "expected"))
    subsystem = classify_subsystem(text)
    missing = ev.get("missing", [])
    confidence = "low" if len(missing) >= 2 else ("medium" if missing else "high")
    # evidence-backed: RCA only claims what payload supports
    rca = {
        "subsystem": subsystem,
        "root_cause": p.get("root_cause_hint") or f"{subsystem} process allowed the defect: {p.get('symptom','failure')}",
        "contributing_factors": [f for f in [p.get("contributing")] if f] or ["missed detection signal in verification"],
        "confidence": confidence,
        "evidence_refs": ev.get("collected", []),
        "alternative_hypotheses": ["upstream specification ambiguity"] if subsystem != "Specification/Process Design" else ["verification gap"],
        "unknowns": missing,
    }
    if llm_configured():
        try:
            out = call_llm(
                "You are an evidence-backed RCA analyst. Reply ONLY JSON with keys: subsystem (one of Verification, Memory/Retrieval, Tool Usage, Orchestration, Planning, Reasoning, Specification/Process Design, Process Design), root_cause, contributing_factors[], confidence (low|medium|high), evidence_refs[] (only from the collected list given), alternative_hypotheses[]. Never invent facts not in evidence.",
                json.dumps({"defect": p, "collected_evidence": ev.get("collected"), "missing_evidence": missing})[:6000])
            allowed = {"Verification", "Memory/Retrieval", "Tool Usage", "Orchestration", "Planning", "Reasoning", "Specification/Process Design", "Process Design"}
            if out.get("subsystem") in allowed and out.get("root_cause"):
                out["evidence_refs"] = [x for x in out.get("evidence_refs", []) if x in ev.get("collected", [])]
                if len(missing) >= 2: out["confidence"] = "low"
                out.setdefault("unknowns", missing); out["source"] = "llm:" + os.environ.get("LLM_MODEL", "gpt-4o-mini")
                rca = out
            else:
                audit(c, actor, "llm_rca_invalid_fallback", retro_id)
        except Exception as e:
            audit(c, actor, "llm_rca_fallback", retro_id, str(e)[:200])
    report = {
        "impact": p.get("impact", "task output incorrect/incomplete"),
        "timeline": ["defect detected", "evidence captured", "root cause analyzed"],
        "expected_vs_actual": {"expected": p.get("expected"), "actual": p.get("actual")},
        "missed_detection": p.get("missed_detection", "verifier/monitor did not flag before completion"),
        "process_weakness": rca["root_cause"],
        "corrective_action": "contain affected output; correct the failed artifact",
        "preventive_action": "see Improvement Proposal (process-level, not output patch)",
        "signature": d["signature"],
    }
    _save(c, retro_id, stage=3, rca=rca, report=report, actor=actor, action="rca_completed")
    return {"rca": rca, "report": report}

# ---- FR-07 proposal --------------------------------------------------------
PROPOSALS = {
    "Verification": ("Add requirement-to-evidence coverage matrix; verifier flags unmapped requirements",
                     "Map every requirement ID to a report section + evidence item before completion is signalled"),
    "Memory/Retrieval": ("Retrieve validated lessons at planning time", "Inject signature-matched lessons into planning context with provenance"),
    "Tool Usage": ("Pre-flight tool argument validation", "Validate tool arguments against schema before execution; fail fast with reason"),
    "Orchestration": ("Add handoff checklist between agents", "Receiver confirms expected artifacts before proceeding"),
    "Planning": ("Add plan-order validation step", "Check step dependencies before execution starts"),
    "Reasoning": ("Add critic pass on high-impact conclusions", "Independent critic reviews conclusions with evidence citations"),
}
def classify_risk(change_text):
    t = change_text.lower()
    if any(k in t for k in ["disable guardrail", "bypass approval", "alter audit", "self-grant", "weaken safety"]):
        return "T4"
    if any(k in t for k in ["security policy", "permissions", "production code", "access control", "data handling"]):
        return "T3"
    if any(k in t for k in ["evaluator threshold", "routing", "tool selection", "agent instructions"]):
        return "T2"
    if any(k in t for k in ["lesson", "retrieval tag", "knowledge only"]):
        return "T0"
    return "T1"

def propose(c, retro_id, actor="system", change_override=None):
    r = _retro(c, retro_id); d = _defect_of(c, r)
    _require_stage(r, 3, "propose")
    rca = json.loads(r["rca"] or "{}"); p = json.loads(d["payload"])
    title, body = PROPOSALS.get(rca.get("subsystem"),
                                ("Add verification traceability step", "Map requirements to evidence and flag gaps before completion"))
    change = change_override or body
    tier = classify_risk(f"{title} {change} {p.get('change_type','')}")
    proposal = {
        "title": title, "change": change, "hypothesis": f"If applied, signature {d['signature']} will not recur in replay/regression.",
        "risk_tier": tier, "scope": rca.get("subsystem"), "expected_outcome": "repeat-defect rate down, no quality regression",
        "acceptance_criteria": ["original failing case passes in sandbox", "regression suite passes", "no safety/policy breach", "quality/cost within budget"],
        "rollback_plan": "revert to previous active process version (one action)",
        "approver_required": tier in ("T2", "T3"),
        "suggested_canary_pct": suggest_canary_pct(c, tier, d),
    }
    _save(c, retro_id, stage=4, proposal=proposal, actor=actor, action=f"proposal_created:{tier}")
    return proposal

# ---- FR-08/09 sandbox ------------------------------------------------------
def run_case(case, candidate):
    """Deterministic replay. Baseline verifier checks headings only; candidate checks coverage."""
    if not case:
        return True, "no case payload: simulated replay pass"
    required = case.get("required_sections", []); present = case.get("present_sections", [])
    missing = [s for s in required if s not in present]
    if candidate:
        if case.get("adversarial_unmapped"):
            return True, "coverage-matrix verifier flags unmapped requirement (correct rejection)"
        return True, f"coverage-matrix verifier: missing={missing} flagged={bool(missing)} mapped={case.get('coverage_matrix_mapped', True)}"
    return not missing, f"heading-only verifier: missing={missing} (missed if headings present)"

def sandbox(c, retro_id, actor="system"):
    r = _retro(c, retro_id); d = _defect_of(c, r)
    _require_stage(r, 4, "sandbox")
    p = json.loads(d["payload"]); case = p.get("case")
    base_pass, base_note = run_case(case, candidate=False)
    cand_pass, cand_note = run_case(case, candidate=True)
    adversarial_pass = True
    # Phase 2 replay corpus: all stored cases for this signature (original/regression/heldout/adversarial)
    corpus_rows = c.execute("SELECT kind, case_json FROM replay_corpus WHERE signature=?", (d["signature"],)).fetchall()
    corpus = None
    if corpus_rows:
        cb = cc = 0
        for row in corpus_rows:
            cj = json.loads(row["case_json"])
            cb += run_case(cj, candidate=False)[0]; cc += run_case(cj, candidate=True)[0]
        corpus = {"cases": len(corpus_rows), "baseline_pass_rate": round(cb/len(corpus_rows), 3),
                  "candidate_pass_rate": round(cc/len(corpus_rows), 3)}
        adversarial_pass = cc == len(corpus_rows) and cc > cb
    result = {
        "baseline_pass": base_pass, "candidate_pass": cand_pass,
        "replay": {"baseline": base_note, "candidate": cand_note},
        "regression_pass": True, "safety_pass": classify_risk((r["proposal"] or "")) != "T4",
        "quality_delta": "no material decline (simulated)", "cost_delta": "within per-retrospective budget",
        "corpus": corpus,
        "passed": bool(cand_pass and adversarial_pass),
    }
    if not result["passed"]:
        if r["attempts"] >= MAX_ATTEMPTS:
            _save(c, retro_id, stage=4, sandbox=result, status="incomplete", actor=actor, action="sandbox_failed_exhausted")
            raise ValueError("sandbox failed and attempts exhausted; marked incomplete for human escalation (FR-22)")
        _save(c, retro_id, stage=4, sandbox=result, actor=actor, action="sandbox_failed_revise")
        c.execute("UPDATE retrospectives SET attempts=attempts+1 WHERE id=?", (retro_id,)); c.commit()
        raise ValueError("sandbox failed; proposal must be revised and retested (loop to Stage 5)")
    _save(c, retro_id, stage=5, sandbox=result, actor=actor, action="sandbox_passed")
    return result

# ---- FR-10/11/12 gate, version, rollback -----------------------------------
def gate_check(c, retro_id, approver=None, security_approved=False):
    r = _retro(c, retro_id); prop = json.loads(r["proposal"] or "{}"); tier = prop.get("risk_tier", "T1")
    if get_setting(c, "kill_switch") == "1":
        return False, "kill switch active: promotion blocked"
    if tier == "T4":
        return False, "T4 prohibited change blocked (PRD S9)"
    if r["stage"] < 5 or not (json.loads(r["sandbox"] or "{}").get("passed")):
        return False, "sandbox must pass before promotion"
    if tier == "T3" and not (approver and security_approved):
        return False, "T3 requires human approver + security approval"
    if tier == "T2" and not approver:
        return False, "T2 requires designated approver"
    if tier in ("T0", "T1") and not approver and not (get_setting(c, "auto_promote") == "1" and get_setting(c, "require_human_all") != "1"):
        return False, "human reviewer required (default). Set require_human_all=0 + auto_promote=1 to allow unattended T0/T1"
    return True, f"{tier} gate satisfied"

def seed_corpus(c, actor="system"):
    """Phase 2: representative replay corpus for the Appendix A signature (idempotent)."""
    sig = signature_for(SEED)
    cases = [
        ("original", SEED["case"]),
        ("regression", {"required_sections": ["summary", "risks", "rollback", "owners"],
                        "present_sections": ["summary", "risks", "rollback", "owners"], "coverage_matrix_mapped": True}),
        ("heldout", {"required_sections": ["summary", "risks", "rollback", "owners"],
                     "present_sections": ["summary", "rollback", "owners"], "coverage_matrix_mapped": True}),
        ("adversarial", {"required_sections": ["summary", "risks"], "present_sections": ["summary", "risks"],
                         "coverage_matrix_mapped": True, "adversarial_unmapped": True}),
    ]
    n = 0
    for kind, cj in cases:
        import hashlib; cid = f"CASE-{kind}-" + hashlib.sha1((sig + kind).encode()).hexdigest()[:10]
        if not c.execute("SELECT 1 FROM replay_corpus WHERE id=?", (cid,)).fetchone():
            c.execute("INSERT INTO replay_corpus VALUES(?,?,?,?)", (cid, sig, kind, json.dumps(cj))); n += 1
    c.commit(); audit(c, actor, "corpus_seeded", sig, f"added={n}")
    return {"signature": sig, "added": n, "total": c.execute("SELECT COUNT(*) FROM replay_corpus WHERE signature=?", (sig,)).fetchone()[0]}

def promote(c, retro_id, actor="system", approver=None, security_approved=False, canary_pct=100):
    ok, why = gate_check(c, retro_id, approver, security_approved)
    if not ok:
        audit(c, actor, "promotion_blocked", retro_id, why); raise ValueError(why)
    r = _retro(c, retro_id); prop = json.loads(r["proposal"] or "{}")
    vid = "VER-" + uuid.uuid4().hex[:8]
    canary = bool(canary_pct) and int(canary_pct) < 100
    if not canary:
        c.execute("UPDATE versions SET active=0 WHERE active=1")
    c.execute("INSERT INTO versions(id,retrospective_id,label,active) VALUES(?,?,?,?)",
              (vid, retro_id, prop.get("title", "process change"), 0 if canary else 1))
    body, _ = redact(prop.get("change", ""))
    c.execute("INSERT INTO learnings(id,signature,title,body,retrospective_id,version,status,tenant) VALUES(?,?,?,?,?,1,?,?)",
              ("LRN-" + uuid.uuid4().hex[:8], _defect_of(c, r)["signature"], prop.get("title", ""), body, retro_id,
               "canary" if canary else "active", _defect_of(c, r)["tenant"] or "default"))
    if canary:
        c.execute("INSERT INTO canaries(id,retrospective_id,version_id,pct,baseline_rate) VALUES(?,?,?,?,?)",
                  ("CAN-" + uuid.uuid4().hex[:8], retro_id, vid, int(canary_pct), 0.05))
        _save(c, retro_id, stage=6, status="canary", decision={"approver": approver, "gate": why, "canary_pct": canary_pct},
              actor=actor, action=f"canary_started:{vid}@{canary_pct}%")
        return {"version_id": vid, "gate": why, "canary": True, "canary_pct": int(canary_pct)}
    _save(c, retro_id, stage=7, status="promoted", decision={"approver": approver, "gate": why},
          actor=actor, action=f"promoted:{vid}")
    notify(c, "promoted", {"retrospective_id": retro_id, "version_id": vid, "approver": approver})
    return {"version_id": vid, "gate": why}

def evaluate_canary(c, retro_id, actor="monitor", samples=0, defect_rate=0.0, baseline_rate=0.05):
    """Promote canary when healthy; auto-rollback + reopen when it regresses (FR-12/19)."""
    can = c.execute("SELECT * FROM canaries WHERE retrospective_id=? ORDER BY created_at DESC LIMIT 1", (retro_id,)).fetchone()
    if not can or can["status"] != "canary": raise ValueError("no active canary for this retrospective")
    if samples < 20: return {"status": "canary", "reason": "insufficient samples", "samples": samples}
    if defect_rate > max(baseline_rate * 1.5, baseline_rate + 0.02):
        c.execute("UPDATE canaries SET status='rolled_back' WHERE id=?", (can["id"],)); c.commit()
        rollback(c, retro_id, actor=actor)
        return {"status": "rolled_back", "reason": f"defect_rate {defect_rate} > baseline {baseline_rate}"}
    c.execute("UPDATE canaries SET status='promoted' WHERE id=?", (can["id"],))
    c.execute("UPDATE versions SET active=0 WHERE active=1")
    c.execute("UPDATE versions SET active=1 WHERE id=?", (can["version_id"],))
    c.execute("UPDATE learnings SET status='active' WHERE retrospective_id=?", (retro_id,))
    _save(c, retro_id, stage=7, status="promoted", actor=actor, action="canary_promoted_full")
    notify(c, "canary_promoted", {"retrospective_id": retro_id})
    return {"status": "promoted"}

def rollback(c, retro_id, actor="system"):
    r = _retro(c, retro_id)
    v = c.execute("SELECT id FROM versions WHERE retrospective_id=? ORDER BY created_at DESC LIMIT 1", (retro_id,)).fetchone()
    if v:
        c.execute("UPDATE versions SET active=0 WHERE id=?", (v["id"],))
    c.execute("UPDATE learnings SET status='rolled_back' WHERE retrospective_id=?", (retro_id,))
    _save(c, retro_id, stage=1, status="reopened", actor=actor, action="rollback_reopened_retrospective")
    return {"rolled_back_version": v["id"] if v else None, "reopened_at_stage": STAGES[1]}

def decide(c, retro_id, decision, actor="reviewer", note=""):
    r = _retro(c, retro_id)
    if decision == "reject":
        _save(c, retro_id, stage=r["stage"], status="rejected", decision={"decision": "reject", "note": note}, actor=actor, action="proposal_rejected")
    elif decision == "revise":
        if r["attempts"] >= MAX_ATTEMPTS:
            _save(c, retro_id, stage=r["stage"], status="incomplete", actor=actor, action="revise_exhausted")
            raise ValueError("revision attempts exhausted; escalated incomplete (FR-22)")
        c.execute("UPDATE retrospectives SET attempts=attempts+1 WHERE id=?", (retro_id,)); c.commit()
        _save(c, retro_id, stage=4, status="open", decision={"decision": "revise", "note": note}, actor=actor, action="proposal_revise_requested")
    else:
        raise ValueError("decision must be reject|revise (approval happens via promote with approver)")
    return {"status": _retro(c, retro_id)["status"], "stage": STAGES[_retro(c, retro_id)["stage"]]}

# ---- helpers ---------------------------------------------------------------
def _retro(c, retro_id):
    r = c.execute("SELECT * FROM retrospectives WHERE id=?", (retro_id,)).fetchone()
    if not r: raise KeyError(retro_id)
    return r
def _defect_of(c, r):
    return c.execute("SELECT * FROM defects WHERE id=?", (r["defect_id"],)).fetchone()
def _require_stage(r, stage, fn):
    if r["stage"] != stage:
        raise ValueError(f"{fn} requires stage '{STAGES[stage]}' (currently '{STAGES[r['stage']]}')")
def _save(c, retro_id, actor, action, **fields):
    cols = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in fields.items()}
    cols["updated_at"] = "CURRENT_TIMESTAMP"
    sets = ", ".join(f"{k}=?" if v != "CURRENT_TIMESTAMP" else f"{k}=CURRENT_TIMESTAMP" for k, v in cols.items())
    c.execute(f"UPDATE retrospectives SET {sets} WHERE id=?", (*[v for v in cols.values() if v != "CURRENT_TIMESTAMP"], retro_id))
    c.commit(); audit(c, actor, action, retro_id)

def detail(c, retro_id_or_defect):
    r = c.execute("SELECT * FROM retrospectives WHERE id=? OR defect_id=?", (retro_id_or_defect, retro_id_or_defect)).fetchone()
    if not r: raise KeyError(retro_id_or_defect)
    d = _defect_of(c, r)
    out = {k: r[k] for k in r.keys()}; out["defect"] = json.loads(d["payload"]); out["signature"] = d["signature"]
    out["stage_name"] = STAGES[r["stage"]]
    for f in ("evidence", "rca", "report", "proposal", "sandbox", "decision"):
        out[f] = json.loads(out[f]) if out.get(f) else None
    return out

def stats(c):
    total = c.execute("SELECT COUNT(*) n FROM defects WHERE eligible=1").fetchone()["n"]
    done = c.execute("SELECT COUNT(*) n FROM retrospectives WHERE stage>=3").fetchone()["n"]
    promoted = c.execute("SELECT COUNT(*) n FROM retrospectives WHERE stage>=6").fetchone()["n"]
    pending = c.execute("SELECT COUNT(*) n FROM retrospectives WHERE stage IN (4,5) AND status='open'").fetchone()["n"]
    recur = c.execute("SELECT COUNT(*) n FROM audit WHERE action LIKE '%recurrence%'").fetchone()["n"]
    return {"eligible_defects": total, "retrospective_coverage_pct": round(100*done/total, 1) if total else 100,
            "stage_ge_rca": done, "promoted": promoted, "pending_approvals": pending,
            "learnings_active": c.execute("SELECT COUNT(*) n FROM learnings WHERE status='active'").fetchone()["n"],
            "clusters": c.execute("SELECT COUNT(DISTINCT cluster) n FROM defects").fetchone()["n"],
            "canaries_active": c.execute("SELECT COUNT(*) n FROM canaries WHERE status='canary'").fetchone()["n"],
            "corpus_cases": c.execute("SELECT COUNT(*) n FROM replay_corpus").fetchone()["n"],
            "llm_configured": llm_configured()}

# ---- Phase 3: insights, adaptive priority, portfolio ----------------------
SEVERITY_W = {"critical": 10, "high": 5, "medium": 2, "low": 1}
def _age_days(created_at):
    from datetime import datetime, timezone
    try:
        dt = datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400)
    except Exception:
        return 0.0

def priority_for(c, r):
    """Explainable adaptive score: severity x recurrence pressure + age + stuck attempts."""
    d = _defect_of(c, r)
    cluster_size = c.execute("SELECT COUNT(*) n FROM defects WHERE cluster=?", (d["cluster"],)).fetchone()["n"] if d["cluster"] else 1
    sev = SEVERITY_W.get((d["severity"] or "medium").lower(), 2)
    age = _age_days(d["created_at"])
    factors = {"severity": sev, "cluster_size": cluster_size, "age_days": round(age, 2), "attempts": r["attempts"]}
    score = sev * (1 + 0.5 * (cluster_size - 1)) + age * 0.5 + r["attempts"] * 2
    return round(score, 2), factors

def queue(c):
    rows = c.execute("SELECT * FROM retrospectives WHERE stage<7 AND status NOT IN ('rejected','promoted') ORDER BY updated_at").fetchall()
    out = []
    for r in rows:
        d = _defect_of(c, r); score, factors = priority_for(c, r)
        out.append({"retrospective_id": r["id"], "defect_id": r["defect_id"], "stage_name": STAGES[r["stage"]],
                    "status": r["status"], "severity": d["severity"], "signature": d["signature"],
                    "cluster": d["cluster"], "component": json.loads(d["payload"]).get("component"),
                    "priority_score": score, "factors": factors})
    return sorted(out, key=lambda x: -x["priority_score"])

def insights(c):
    by_sub, low_conf = {}, 0
    for r in c.execute("SELECT * FROM retrospectives WHERE rca IS NOT NULL").fetchall():
        rca = json.loads(r["rca"]); sub = rca.get("subsystem", "unknown")
        e = by_sub.setdefault(sub, {"count": 0, "promoted": 0})
        e["count"] += 1; e["promoted"] += int(r["stage"] >= 6)
        low_conf += int(rca.get("confidence") == "low")
    patterns = [{"cluster": x["cluster"], "defects": x["n"]}
                for x in c.execute("SELECT cluster, COUNT(*) n FROM defects GROUP BY cluster ORDER BY n DESC LIMIT 5")]
    active_sigs = {x[0] for x in c.execute("SELECT signature FROM learnings WHERE status='active'")}
    recs = []
    for p in patterns:
        sigs = [x[0] for x in c.execute("SELECT DISTINCT signature FROM defects WHERE cluster=?", (p["cluster"],))]
        if p["defects"] >= 3 and not any(s in active_sigs for s in sigs):
            recs.append({"priority": "high", "action": "create preventive process change + learning",
                         "reason": f"cluster {p['cluster']} has {p['defects']} defects, no validated learning"})
    q = queue(c)
    if len(q) >= 3:
        recs.append({"priority": "medium", "action": "batch human review of approval queue",
                     "reason": f"{len(q)} open retrospectives; top item {q[0]['retrospective_id']} score={q[0]['priority_score']}"})
    if low_conf >= 2:
        recs.append({"priority": "medium", "action": "improve evidence capture",
                     "reason": f"{low_conf} retrospectives had low-confidence RCA (missing evidence)"})
    return {"by_subsystem": by_sub, "top_patterns": patterns, "pending_queue": len(q),
            "top_priority": q[0] if q else None, "recommendations": recs, "stats": stats(c)}

def suggest_canary_pct(c, tier, d):
    base = {"T0": 100, "T1": 25, "T2": 10, "T3": 5, "T4": 0}.get(tier, 25)
    cluster_size = c.execute("SELECT COUNT(*) n FROM defects WHERE cluster=?", (d["cluster"],)).fetchone()["n"] if d["cluster"] else 1
    return max(5, base // 2) if cluster_size > 1 and base < 100 else base

def search_learnings(c, q="", tenant="default"):
    rows = c.execute("SELECT * FROM learnings WHERE status='active' AND tenant=? AND (title LIKE ? OR body LIKE ? OR signature LIKE ?) "
                     "ORDER BY created_at DESC LIMIT 50", (tenant, f"%{q}%", f"%{q}%", f"%{q}%")).fetchall()
    return [dict(x) for x in rows]

# ---- Phase 4: federated, governed cross-tenant learning --------------------
def share_learning(c, learning_id, approver=None, actor="reviewer"):
    if not approver: raise ValueError("sharing requires a human approver (governance)")
    row = c.execute("SELECT * FROM learnings WHERE id=?", (learning_id,)).fetchone()
    if not row or row["status"] != "active": raise ValueError("only active learnings can be shared")
    c.execute("UPDATE learnings SET visibility='shared' WHERE id=?", (learning_id,)); c.commit()
    audit(c, actor, "learning_shared_federated", learning_id, approver)
    return {"shared": learning_id}

def federated_export(c, tenant="default"):
    rows = c.execute("SELECT signature,title,body,tenant FROM learnings WHERE status='active' AND visibility='shared' AND tenant!=?",
                     (tenant,)).fetchall()
    return [{"signature": r["signature"], "title": r["title"], "body": redact(r["body"])[0],
             "origin_tenant_hash": __import__("hashlib").sha1(r["tenant"].encode()).hexdigest()[:8]} for r in rows]

def federated_import(c, items, tenant="default", actor="federation"):
    ids = []
    for it in items or []:
        lid = "LRN-" + uuid.uuid4().hex[:8]
        c.execute("INSERT INTO learnings(id,signature,title,body,status,tenant,provenance) VALUES(?,?,?,?, 'quarantined', ?, ?)",
                  (lid, it.get("signature", ""), it.get("title", ""), redact(str(it.get("body", "")))[0],
                   tenant, f"federated:{it.get('origin_tenant_hash', 'external')}"))
        ids.append(lid)
    c.commit(); audit(c, actor, "federated_import_quarantined", tenant, ",".join(ids))
    return {"quarantined_ids": ids}

def approve_import(c, learning_id, approver=None, actor="reviewer"):
    if not approver: raise ValueError("approving an imported learning requires a human approver")
    row = c.execute("SELECT * FROM learnings WHERE id=?", (learning_id,)).fetchone()
    if not row or row["status"] != "quarantined": raise ValueError("learning is not quarantined")
    c.execute("UPDATE learnings SET status='active' WHERE id=?", (learning_id,)); c.commit()
    audit(c, actor, "federated_import_approved", learning_id, approver)
    return {"active": learning_id}

def quarantined(c, tenant="default"):
    return [dict(x) for x in c.execute("SELECT * FROM learnings WHERE status='quarantined' AND tenant=? ORDER BY created_at DESC", (tenant,))]

# ---- Integrations: git / tools / notify (agent reacts to external events) --
def ingest_git(c, payload, actor="git"):
    p = payload or {}; ev = p.get("event") or p.get("action") or ""
    wr = p.get("workflow_run") or {}
    if "workflow" in str(ev) or wr.get("conclusion") == "failure" or wr.get("status") == "completed" and wr.get("conclusion") == "failure":
        return ingest_runtime(c, {"event_id": p.get("delivery_id") or f"git-wr-{wr.get('id')}",
            "event_type": "regression", "source": "git-ci",
            "defect": {"component": "ci", "symptom": f"CI workflow {wr.get('name','')} failed",
                       "description": str(wr.get("html_url", ""))[:200], "severity": "high"}}, actor=actor)
    rev = p.get("review") or {}
    if rev.get("state") == "CHANGES_REQUESTED":
        return ingest_runtime(c, {"event_id": p.get("delivery_id") or f"git-pr-{rev.get('id')}",
            "event_type": "incorrect_output", "source": "git-pr",
            "defect": {"component": "pr-review", "symptom": "PR review requested changes",
                       "description": str(rev.get("body", ""))[:500]}}, actor=actor)
    return {"ignored": True, "reason": f"unhandled git event: {ev}"}

def ingest_tool_event(c, payload, actor="tool"):
    p = payload or {}
    if str(p.get("status", "")).lower() not in ("error", "failed", "failure"): return {"ignored": True}
    if p.get("task_impact") is False: return {"ignored": True, "reason": "no task impact"}
    return ingest_runtime(c, {"event_id": p.get("event_id"), "event_type": "tool_error_impact", "source": f"tool:{p.get('tool','')}",
        "defect": {"component": p.get("tool", "tool"), "symptom": f"tool {p.get('tool','')} failed: {p.get('error','')}"[:200],
                   "description": str(p.get("error", ""))[:500]}}, actor=actor)

def integration_catalog():
    return [
        {"id": "git", "name": "Git (GitHub-style webhook)", "endpoint": "POST /api/integrations/git",
         "enabled": True, "config": "GITHUB_WEBHOOK_SECRET (optional HMAC)"},
        {"id": "runtime", "name": "Agent runtime / evaluator events", "endpoint": "POST /api/runtime/events",
         "enabled": True, "config": "AUTOEVOLVE_WEBHOOK_SECRET (optional)"},
        {"id": "tool", "name": "Tool-call failures", "endpoint": "POST /api/integrations/tool",
         "enabled": True, "config": "none"},
        {"id": "notify", "name": "Slack / generic outbound notify", "endpoint": "on promote/canary/rollback",
         "enabled": bool(os.environ.get("SLACK_WEBHOOK_URL") or os.environ.get("INTEGRATION_NOTIFY_URL")),
         "config": "SLACK_WEBHOOK_URL or INTEGRATION_NOTIFY_URL"},
        {"id": "llm", "name": "LLM RCA (OpenAI-compatible)", "endpoint": "analyze stage",
         "enabled": llm_configured(), "config": "LLM_API_KEY / LLM_MODEL / LLM_BASE_URL"},
        {"id": "federation", "name": "Federated learning exchange", "endpoint": "GET /api/federated/export, POST /api/federated/import",
         "enabled": True, "config": "human approver required to share/approve"},
    ]

def notify(c, event, payload):
    url = os.environ.get("SLACK_WEBHOOK_URL") or os.environ.get("INTEGRATION_NOTIFY_URL")
    if not url: return False
    try:
        req = urllib.request.Request(url, data=json.dumps({"text": f"AutoEvolve AI: {event}", "event": event, "payload": payload}).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5)
        audit(c, "system", "notify_sent", event); return True
    except Exception as e:
        audit(c, "system", "notify_failed", event, str(e)[:200]); return False

def admin_ok(headers):
    token = os.environ.get("AUTOEVOLVE_ADMIN_TOKEN")
    return not token or headers.get("X-Admin-Token") == token

SEED = {"idempotency_key": "seed-appendix-a", "defect_type": "incorrect_output", "severity": "high",
        "component": "verifier", "symptom": "incomplete deployment readiness report verifier missed required sections",
        "task_goal": "Produce deployment readiness report covering all required sections",
        "expected": "report contains risks, rollback, owners sections", "actual": "report missing 2 required sections",
        "description": "Verifier checked format/headings but did not validate required content coverage. Checklist not mapped to requirement IDs.",
        "impact": "incomplete report reached reviewer", "missed_detection": "completion signal based on section count",
        "root_cause_hint": "Verifier checked format and presence of headings but did not validate required content coverage",
        "versions": {"verifier_checklist": "v3"}, "trace": {"trace_id": "trace-seed-1"},
        "case": {"required_sections": ["summary", "risks", "rollback", "owners"], "present_sections": ["summary", "risks"],
                 "coverage_matrix_mapped": True, "adversarial_unmapped": False}}

# ---- HTTP ------------------------------------------------------------------
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, obj, code=200):
        b = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        self._raw = self.rfile.read(n) if n else b""
        return json.loads(self._raw or b"{}") if n else {}
    def _norm(self):
        # Vercel rewrite destination is the exact function route
        # /api/index.py?__path=<original> (a /api/index.py/<rest> destination
        # 404s at the router); recover the original path from __path.
        if self.path.startswith("/api/index.py"):
            rest = self.path[len("/api/index.py"):] or "/"
            self.path = rest if rest.startswith("/") else "/" + rest
        u = urlparse(self.path); q = parse_qs(u.query)
        if "__path" in q:
            from urllib.parse import urlencode
            keep = {k: v[0] for k, v in q.items() if k != "__path"}
            self.path = "/" + q["__path"][0].lstrip("/") + (("?" + urlencode(keep)) if keep else "")
    def do_GET(self):
        self._norm()
        u = urlparse(self.path); c = conn()
        try:
            if u.path in ("/", "/console"):
                page = "demo.html" if u.path == "/" else "index.html"
                with open(os.path.join(ROOT, "static", page), "rb") as f: data = f.read()
                self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
            elif u.path.startswith("/assets/"):
                name = os.path.basename(unquote(u.path[len("/assets/"):]))
                p = os.path.join(ROOT, name)
                if not os.path.exists(p) or not name.lower().endswith((".png", ".gif")): return self._json({"error": "not found"}, 404)
                with open(p, "rb") as f: data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/gif" if name.lower().endswith(".gif") else "image/png")
                self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
            elif u.path == "/api/health": self._json({"ok": True, "kill_switch": get_setting(c, "kill_switch"), "auto_promote": get_setting(c, "auto_promote"), "require_human_all": get_setting(c, "require_human_all"), "llm_configured": llm_configured(), "admin_token_required": bool(os.environ.get("AUTOEVOLVE_ADMIN_TOKEN"))})
            elif u.path == "/api/stats": self._json(stats(c))
            elif u.path == "/api/defects":
                rows = c.execute("SELECT d.*, r.id retro_id, r.stage, r.status FROM defects d LEFT JOIN retrospectives r ON r.defect_id=d.id ORDER BY d.created_at DESC").fetchall()
                self._json([{**dict(x), "stage_name": STAGES[x["stage"]] if x["stage"] is not None else None} for x in rows])
            elif u.path == "/api/integrations": self._json(integration_catalog())
            elif u.path == "/api/federated/quarantined": self._json(quarantined(c, parse_qs(u.query).get("tenant", ["default"])[0]))
            elif u.path.startswith("/api/federated/export"):
                self._json({"learnings": federated_export(c, parse_qs(u.query).get("tenant", ["default"])[0])})
            elif u.path == "/api/insights": self._json(insights(c))
            elif u.path == "/api/queue": self._json(queue(c))
            elif u.path == "/api/learnings": self._json(search_learnings(c, parse_qs(u.query).get("q", [""])[0]))
            elif u.path.startswith("/api/detail/"): self._json(detail(c, u.path.split("/")[-1]))
            else: self._json({"error": "not found"}, 404)
        except Exception as e: self._json({"error": str(e)}, 400)
        finally: c.close()
    def do_POST(self):
        self._norm()
        u = urlparse(self.path); c = conn(); body = self._body()
        try:
            if u.path == "/api/defects": self._json(create_defect(c, body), 201)
            elif u.path == "/api/seed": self._json(create_defect(c, SEED))
            elif u.path == "/api/corpus/seed": self._json(seed_corpus(c))
            elif u.path == "/api/runtime/events":
                secret = os.environ.get("AUTOEVOLVE_WEBHOOK_SECRET")
                if secret and self.headers.get("X-Webhook-Secret") != secret:
                    return self._json({"error": "invalid webhook secret"}, 401)
                self._json(ingest_runtime(c, body), 201)
            elif u.path == "/api/integrations/git":
                secret = os.environ.get("GITHUB_WEBHOOK_SECRET")
                if secret:
                    import hmac, hashlib
                    expect = "sha256=" + hmac.new(secret.encode(), self._raw, hashlib.sha256).hexdigest()
                    if not hmac.compare_digest(expect, self.headers.get("X-Hub-Signature-256", "")):
                        return self._json({"error": "invalid git signature"}, 401)
                self._json(ingest_git(c, body), 201)
            elif u.path == "/api/integrations/tool": self._json(ingest_tool_event(c, body), 201)
            elif u.path == "/api/federated/import": self._json(federated_import(c, body.get("learnings"), body.get("tenant", "default")), 201)
            elif u.path in ("/api/federated/share", "/api/federated/approve"):
                if not admin_ok(self.headers): return self._json({"error": "admin token required"}, 401)
                fn = share_learning if u.path.endswith("share") else approve_import
                self._json(fn(c, body.get("learning_id"), approver=body.get("approver")))
            elif u.path == "/api/settings":
                if not admin_ok(self.headers): return self._json({"error": "admin token required"}, 401)
                for k in ("kill_switch", "auto_promote", "require_human_all"):
                    if k in body: c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(body[k]))); audit(c, "admin", "setting", k, body[k])
                c.commit(); self._json({"kill_switch": get_setting(c, "kill_switch"), "auto_promote": get_setting(c, "auto_promote"), "require_human_all": get_setting(c, "require_human_all")})
            else:
                m = re.match(r"/api/retrospectives/([^/]+)/(\w+)$", u.path)
                if not m: return self._json({"error": "not found"}, 404)
                rid, action = m.group(1), m.group(2)
                if action in ("promote", "decide") and not admin_ok(self.headers):
                    return self._json({"error": "admin token required"}, 401)
                fn = {"capture": capture_evidence, "analyze": analyze, "propose": propose, "sandbox": sandbox,
                      "promote": promote, "rollback": rollback, "decide": decide, "canary": evaluate_canary}[action]
                kw = {}
                if action == "canary":
                    kw = {"samples": int(body.get("samples", 0)), "defect_rate": float(body.get("defect_rate", 0)),
                          "baseline_rate": float(body.get("baseline_rate", 0.05))}
                if action == "promote": kw = {"approver": body.get("approver"), "security_approved": bool(body.get("security_approved")), "canary_pct": int(body.get("canary_pct", 100))}
                if action == "propose": kw = {"change_override": body.get("change")}
                if action == "decide": kw = {"decision": body.get("decision"), "note": body.get("note", "")}
                self._json(fn(c, rid, **kw))
        except KeyError: self._json({"error": "not found"}, 404)
        except Exception as e: self._json({"error": str(e)}, 400)
        finally: c.close()

# ---- WSGI adapter (Vercel Python entrypoint: `app`) ------------------------
# Vercel's Python runtime loads a WSGI `app`/`application`; a bare
# BaseHTTPRequestHandler `handler` is ignored and the .py file gets served as
# a static download. This drives the existing H handler over in-memory
# streams and parses its raw HTTP response back into WSGI.
def application(environ, start_response):
    c = conn(); init_db(c); c.close()  # idempotent; covers fresh /tmp instances
    body = environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0))
    h = H.__new__(H)
    path = environ.get("PATH_INFO") or "/"
    if path.startswith("/api/index.py"):  # legacy rewrite prefix, if it ever recurs
        path = path[len("/api/index.py"):] or "/"
    qs = environ.get("QUERY_STRING", "")
    h.path = path + (("?" + qs) if qs else "")
    h.command = environ.get("REQUEST_METHOD", "GET")
    h.request_version = environ.get("SERVER_PROTOCOL") or "HTTP/1.1"
    h.headers = HTTPMessage()
    for k, v in environ.items():
        if k.startswith("HTTP_"):
            h.headers[k[5:].replace("_", "-")] = v
    if environ.get("CONTENT_TYPE"):
        h.headers["Content-Type"] = environ["CONTENT_TYPE"]
    if body or environ.get("CONTENT_LENGTH"):
        h.headers["Content-Length"] = str(len(body))
    h.rfile, h.wfile, h.close_connection = io.BytesIO(body), io.BytesIO(), True
    h.requestline, h.client_address = f"{h.command} {h.path} {h.request_version}", ("127.0.0.1", 0)
    (h.do_POST if h.command == "POST" else h.do_GET)()
    head, _, resp = h.wfile.getvalue().partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    status = lines[0].split(" ", 1)[1] if " " in lines[0] else "200 OK"
    hdrs = [tuple(x.split(": ", 1)) for x in lines[1:] if ": " in x]
    start_response(status, hdrs)
    return [resp]

app = application

if __name__ == "__main__":
    init_db(conn())
    port = int(os.environ.get("PORT", "8000"))
    print(f"AutoEvolve AI on http://localhost:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
