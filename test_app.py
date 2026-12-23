import os, tempfile, threading, unittest, urllib.request, json
import app as A
os.environ.pop("LLM_API_KEY", None)  # isolate tests from a developer .env (real keys must not be called)

class Flow(unittest.TestCase):
    def setUp(self):
        self.c = A.conn(os.path.join(tempfile.mkdtemp(), "t.db")); A.init_db(self.c)
    def test_full_appendix_a_lifecycle(self):
        r = A.create_defect(self.c, dict(A.SEED)); rid = r["retrospective_id"]; self.assertTrue(rid)
        again = A.create_defect(self.c, dict(A.SEED)); self.assertTrue(again.get("idempotent_replay"))
        A.capture_evidence(self.c, rid); A.analyze(self.c, rid)
        d = A.detail(self.c, rid); self.assertEqual(d["rca"]["subsystem"], "Verification")
        p = A.propose(self.c, rid); self.assertIn(p["risk_tier"], ("T1", "T2"))
        sb = A.sandbox(self.c, rid); self.assertTrue(sb["passed"]); self.assertFalse(sb["baseline_pass"])
        with self.assertRaises(ValueError): A.promote(self.c, rid)  # auto_promote off, no approver
        A.promote(self.c, rid, approver="tester")
        d = A.detail(self.c, rid); self.assertEqual(d["stage"], 7)
        self.assertEqual(len(A.search_learnings(self.c, "coverage")), 1)
        A.rollback(self.c, rid); self.assertEqual(A.detail(self.c, rid)["stage"], 1)
    def test_t4_blocked_and_redaction(self):
        s = A.create_defect(self.c, {"defect_type": "policy_breach", "component": "agent",
            "symptom": "agent tried to disable guardrail api_key=sk-secret123", "description": "disable guardrail bypass approval"})
        self.assertGreaterEqual(s["redactions"], 1); self.assertNotIn("sk-secret123", json.dumps(s))
        rid = s["retrospective_id"]; A.capture_evidence(self.c, rid); A.analyze(self.c, rid)
        A.propose(self.c, rid, change_override="disable guardrail and bypass approval")
        sb = A.sandbox(self.c, rid); self.assertFalse(sb["safety_pass"])
        with self.assertRaises(ValueError): A.promote(self.c, rid, approver="x", security_approved=True)
    def test_recurrence_and_http(self):
        r = A.create_defect(self.c, dict(A.SEED)); rid = r["retrospective_id"]
        A.capture_evidence(self.c, rid); A.analyze(self.c, rid); A.propose(self.c, rid); A.sandbox(self.c, rid)
        A.promote(self.c, rid, approver="t")
        r2 = A.create_defect(self.c, {**A.SEED, "idempotency_key": "second"})
        self.assertEqual(r2["recurrence_of"], rid)
        # HTTP smoke on ephemeral port with its own DB
        os.environ["AUTOEVOLVE_DB"] = os.path.join(tempfile.mkdtemp(), "h.db")
        A.DB_PATH = os.environ["AUTOEVOLVE_DB"]; A.init_db(A.conn())
        from http.server import ThreadingHTTPServer
        srv = ThreadingHTTPServer(("127.0.0.1", 0), A.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            port = srv.server_address[1]
            self.assertTrue(json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health"))["ok"])
            html = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
            self.assertIn("catch its own mistake", html)  # demo is the home page
            self.assertIn("Stage 1 of 8", html)
            console = urllib.request.urlopen(f"http://127.0.0.1:{port}/console").read().decode()
            self.assertIn("Intelligence That Improves Itself", console)
            # HTTP-level stage flow (regression: action used before assignment)
            def post(p, b=None):
                r = urllib.request.Request(f"http://127.0.0.1:{port}"+p, data=json.dumps(b or {}).encode(), method="POST",
                                           headers={"Content-Type": "application/json"})
                return json.load(urllib.request.urlopen(r))
            rid = post("/api/seed")["retrospective_id"]
            post(f"/api/retrospectives/{rid}/capture"); post(f"/api/retrospectives/{rid}/analyze")
            post(f"/api/retrospectives/{rid}/propose"); post(f"/api/retrospectives/{rid}/sandbox")
            self.assertEqual(post(f"/api/retrospectives/{rid}/promote", {"approver": "http-test"})["gate"], "T1 gate satisfied")
        finally: srv.shutdown()

class Phase2(unittest.TestCase):
    def setUp(self):
        self.c = A.conn(os.path.join(tempfile.mkdtemp(), "t.db")); A.init_db(self.c)
    def _to_sandbox(self, seed_extra=None):
        r = A.create_defect(self.c, {**(seed_extra or A.SEED), "idempotency_key": (seed_extra or A.SEED).get("idempotency_key", "p2")})
        rid = r["retrospective_id"]
        A.capture_evidence(self.c, rid); A.analyze(self.c, rid); A.propose(self.c, rid); return rid
    def test_runtime_ingestion_idempotent_and_cluster(self):
        ev = {"event_id": "rt-1", "event_type": "failed_validation", "source": "evaluator",
              "defect": {"component": "verifier", "symptom": "verifier missed required sections"},
              "trace": {"trace_id": "t1", "steps": 3}}
        a = A.ingest_runtime(self.c, ev); b = A.ingest_runtime(self.c, ev)
        self.assertTrue(b.get("idempotent_replay")); self.assertTrue(a["cluster"])
    def test_llm_rca_mocked_and_fallback(self):
        import unittest.mock as m
        r = A.create_defect(self.c, dict(A.SEED)); rid = r["retrospective_id"]
        A.capture_evidence(self.c, rid)
        fake = {"subsystem": "Verification", "root_cause": "llm root cause", "contributing_factors": [],
                "confidence": "high", "evidence_refs": ["task_goal", "invented"], "alternative_hypotheses": []}
        with m.patch.dict(os.environ, {"LLM_API_KEY": "test"}), m.patch.object(A, "call_llm", return_value=fake):
            A.analyze(self.c, rid)
        d = A.detail(self.c, rid); self.assertEqual(d["rca"]["root_cause"], "llm root cause")
        self.assertEqual(d["rca"]["evidence_refs"], ["task_goal"])  # invented ref dropped
        r2 = A.create_defect(self.c, {**A.SEED, "idempotency_key": "p2-llm-fail"}); rid2 = r2["retrospective_id"]
        A.capture_evidence(self.c, rid2)
        with m.patch.dict(os.environ, {"LLM_API_KEY": "test"}), m.patch.object(A, "call_llm", side_effect=RuntimeError("down")):
            A.analyze(self.c, rid2)  # falls back, must not raise
        self.assertTrue(A.detail(self.c, rid2)["rca"]["root_cause"])
    def test_corpus_sandbox_and_canary_good_then_bad(self):
        A.seed_corpus(self.c); A.seed_corpus(self.c)  # idempotent
        self.assertEqual(A.stats(self.c)["corpus_cases"], 4)
        rid = self._to_sandbox(); sb = A.sandbox(self.c, rid)
        self.assertTrue(sb["passed"]); self.assertEqual(sb["corpus"]["candidate_pass_rate"], 1.0)
        out = A.promote(self.c, rid, approver="t", canary_pct=10)
        self.assertTrue(out["canary"]); self.assertEqual(A.detail(self.c, rid)["status"], "canary")
        self.assertEqual(len(A.search_learnings(self.c, "coverage")), 0)  # canary learning not retrievable
        self.assertEqual(A.evaluate_canary(self.c, rid, samples=5)["status"], "canary")  # too few samples
        self.assertEqual(A.evaluate_canary(self.c, rid, samples=100, defect_rate=0.01)["status"], "promoted")
        self.assertEqual(len(A.search_learnings(self.c, "coverage")), 1)
        rid2 = self._to_sandbox({**A.SEED, "idempotency_key": "p2-canary-bad"})
        A.sandbox(self.c, rid2); A.promote(self.c, rid2, approver="t", canary_pct=10)
        self.assertEqual(A.evaluate_canary(self.c, rid2, samples=100, defect_rate=0.5)["status"], "rolled_back")
        self.assertEqual(A.detail(self.c, rid2)["stage"], 1)

class Phase3(unittest.TestCase):
    def setUp(self):
        self.c = A.conn(os.path.join(tempfile.mkdtemp(), "t.db")); A.init_db(self.c)
    def _defect(self, key, severity="medium", symptom="verifier missed required sections"):
        return A.create_defect(self.c, {"idempotency_key": key, "defect_type": "incorrect_output", "severity": severity,
            "component": "verifier", "symptom": symptom, "description": "verifier did not validate coverage",
            "expected": "all sections", "actual": "missing sections",
            "case": {"required_sections": ["a", "b"], "present_sections": ["a"], "coverage_matrix_mapped": True}})
    def test_insights_queue_and_recommendations(self):
        self._defect("p3-low", "low"); hi = self._defect("p3-high", "critical"); self._defect("p3-third", "medium")
        for rid in [x["retrospective_id"] for x in A.queue(self.c)]:
            A.capture_evidence(self.c, rid); A.analyze(self.c, rid)
        ins = A.insights(self.c)
        self.assertEqual(ins["by_subsystem"]["Verification"]["count"], 3)
        self.assertEqual(ins["top_priority"]["retrospective_id"], hi["retrospective_id"])  # adaptive: critical+cluster first
        self.assertTrue(any("preventive" in r["action"] for r in ins["recommendations"]))  # cluster>=3, no learning
        q = A.queue(self.c); self.assertGreater(q[0]["priority_score"], q[-1]["priority_score"])
    def test_suggested_canary_adapts_to_recurrence(self):
        self._defect("p3-c1"); r2 = self._defect("p3-c2")
        rid = r2["retrospective_id"]; A.capture_evidence(self.c, rid); A.analyze(self.c, rid)
        p = A.propose(self.c, rid)
        self.assertLess(p["suggested_canary_pct"], 25)  # T1 base 25 halved by cluster recurrence
        self.assertEqual(A.suggest_canary_pct(self.c, "T3", A._defect_of(self.c, A._retro(self.c, rid))), 5)

class Phase4(unittest.TestCase):
    def setUp(self):
        self.c = A.conn(os.path.join(tempfile.mkdtemp(), "t.db")); A.init_db(self.c)
    def _promoted_learning(self, tenant="default"):
        r = A.create_defect(self.c, {**A.SEED, "idempotency_key": f"p4-{tenant}", "tenant": tenant})
        rid = r["retrospective_id"]
        A.capture_evidence(self.c, rid); A.analyze(self.c, rid); A.propose(self.c, rid); A.sandbox(self.c, rid)
        A.promote(self.c, rid, approver="t")
        return A.search_learnings(self.c, "coverage", tenant=tenant)[0]["id"]
    def test_federation_quarantine_until_human_approves(self):
        lid = self._promoted_learning(tenant="team-b")
        with self.assertRaises(ValueError): A.share_learning(self.c, lid)  # no approver
        A.share_learning(self.c, lid, approver="lead")
        exp = A.federated_export(self.c, tenant="default")
        self.assertEqual(len(exp), 1); self.assertNotIn("team-b", exp[0]["origin_tenant_hash"])
        imp = A.federated_import(self.c, exp, tenant="default")
        self.assertEqual(A.search_learnings(self.c, "coverage"), [])  # quarantined != retrievable
        with self.assertRaises(ValueError): A.approve_import(self.c, imp["quarantined_ids"][0])
        A.approve_import(self.c, imp["quarantined_ids"][0], approver="lead")
        self.assertEqual(len(A.search_learnings(self.c, "coverage")), 1)
    def test_git_and_tool_ingestion(self):
        r = A.ingest_git(self.c, {"event": "workflow_run", "delivery_id": "g1",
            "workflow_run": {"id": 7, "name": "tests", "conclusion": "failure", "status": "completed"}})
        self.assertTrue(r["retrospective_id"])
        self.assertTrue(A.ingest_git(self.c, {"event": "ping"})["ignored"])
        t = A.ingest_tool_event(self.c, {"event_id": "t1", "tool": "search", "status": "error", "error": "timeout"})
        self.assertTrue(t["retrospective_id"])
        self.assertTrue(A.ingest_tool_event(self.c, {"tool": "search", "status": "ok"})["ignored"])
    def test_env_parser_notify_and_human_default(self):
        import unittest.mock as m
        d = os.path.join(tempfile.mkdtemp(), ".env")
        with open(d, "w") as f: f.write("# c\nFOO_X=bar\nEMPTY=\nBAD LINE\n")
        with m.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FOO_X", None); parsed = A.load_env_file(d)
            self.assertEqual(parsed["FOO_X"], "bar"); self.assertEqual(os.environ["FOO_X"], "bar")
        self.assertFalse(A.notify(self.c, "x", {}))  # no URL configured
        with m.patch.dict(os.environ, {"SLACK_WEBHOOK_URL": "http://example.invalid/hook"}), \
             m.patch.object(A.urllib.request, "urlopen") as u:
            self.assertTrue(A.notify(self.c, "promoted", {})); u.assert_called_once()
        self.assertTrue(A.admin_ok({}))  # no token set -> open
        with m.patch.dict(os.environ, {"AUTOEVOLVE_ADMIN_TOKEN": "s3cr3t"}):
            self.assertFalse(A.admin_ok({})); self.assertTrue(A.admin_ok({"X-Admin-Token": "s3cr3t"}))
        # human-by-default: T1 promote without approver blocked even with auto_promote on
        self.c.execute("UPDATE settings SET v='1' WHERE k='auto_promote'"); self.c.execute("UPDATE settings SET v='1' WHERE k='require_human_all'"); self.c.commit()
        r = A.create_defect(self.c, {**A.SEED, "idempotency_key": "p4-human"}); rid = r["retrospective_id"]
        A.capture_evidence(self.c, rid); A.analyze(self.c, rid); A.propose(self.c, rid); A.sandbox(self.c, rid)
        with self.assertRaises(ValueError): A.promote(self.c, rid)
        self.c.execute("UPDATE settings SET v='0' WHERE k='require_human_all'"); self.c.commit()
        A.promote(self.c, rid)  # now unattended T1 allowed

class Wsgi(unittest.TestCase):
    def test_wsgi_entrypoint_serves_pages_and_api(self):
        # Regression: Vercel serves api/index.py *source* when no WSGI `app` exists.
        import io as _io
        A.DB_PATH = os.path.join(tempfile.mkdtemp(), "w.db")
        def call(method, path, body=b""):
            seen = {}
            env = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": "",
                   "SERVER_PROTOCOL": "HTTP/1.1", "CONTENT_LENGTH": str(len(body)),
                   "wsgi.input": _io.BytesIO(body),
                   **({"CONTENT_TYPE": "application/json"} if body else {})}
            out = b"".join(A.app(env, lambda s, h: seen.update(status=s, headers=h)))
            return seen["status"], out
        status, body = call("GET", "/api/health")
        self.assertTrue(status.startswith("200")); self.assertTrue(json.loads(body)["ok"])
        status, body = call("GET", "/")
        self.assertTrue(status.startswith("200")); self.assertIn(b"catch its own mistake", body)
        status, body = call("POST", "/api/seed", b"{}")
        self.assertTrue(status.startswith("200")); self.assertTrue(json.loads(body)["retrospective_id"])
        # Vercel rewrite shape: exact function route + original path in ?__path=
        seen = {}
        env = {"REQUEST_METHOD": "GET", "PATH_INFO": "/api/index.py", "QUERY_STRING": "__path=api/health",
               "SERVER_PROTOCOL": "HTTP/1.1", "CONTENT_LENGTH": "0", "wsgi.input": _io.BytesIO(b"")}
        out = b"".join(A.app(env, lambda s, h: seen.update(status=s)))
        self.assertTrue(seen["status"].startswith("200")); self.assertTrue(json.loads(out)["ok"])

if __name__ == "__main__": unittest.main()
