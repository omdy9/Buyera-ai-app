"""
Comprehensive unit tests for Buyera AI (all external calls mocked).

Run with:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

# Ensure project root is importable
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Set deterministic dev env before importing backend modules
os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("TOKEN_SECRET", "unit-test-secret-key-at-least-32-chars")
os.environ.setdefault("MONGO_URI", "")

from fastapi.testclient import TestClient

from backend import auth, cert_checker, firecrawl_client, job_store, llm, security, verifier
from backend import ai_tools, scraper_google


# ---------------------------------------------------------------------------
# 1. Authentication & Authorization
# ---------------------------------------------------------------------------

class TestAuthSecurity(unittest.TestCase):
    def test_password_strength(self):
        with self.assertRaises(ValueError):
            auth.validate_password_strength("short1")
        with self.assertRaises(ValueError):
            auth.validate_password_strength("onlyletters")
        with self.assertRaises(ValueError):
            auth.validate_password_strength("12345678")
        auth.validate_password_strength("SecurePass1")

    def test_password_hash_and_verify(self):
        hashed = auth.hash_password("MyPass123")
        self.assertNotEqual(hashed, "MyPass123")
        self.assertTrue(auth.verify_password("MyPass123", hashed))
        self.assertFalse(auth.verify_password("WrongPass1", hashed))

    def test_token_roundtrip_and_tamper(self):
        tok = auth.create_token("user_abc123")
        self.assertEqual(auth.decode_token(tok), "user_abc123")
        self.assertIsNone(auth.decode_token(tok + "x"))
        self.assertIsNone(auth.decode_token("not-a-valid-token"))

    def test_production_requires_strong_secret(self):
        with patch.dict(os.environ, {"APP_ENV": "production", "TOKEN_SECRET": ""}):
            with self.assertRaises(RuntimeError):
                auth.get_signing_secret()
        with patch.dict(os.environ, {"APP_ENV": "production", "TOKEN_SECRET": "buyera-default-secret-change-me"}):
            with self.assertRaises(RuntimeError):
                auth.get_signing_secret()

    def test_register_always_assigns_user_role(self):
        fake_col = MagicMock()
        fake_col.find_one.return_value = None
        with patch.object(auth, "_users_col", return_value=fake_col):
            user = auth.register_user("alice", "AlicePass1", "alice@example.com")
        self.assertEqual(user["role"], "user")
        inserted = fake_col.insert_one.call_args[0][0]
        self.assertEqual(inserted["role"], "user")
        self.assertNotEqual(inserted["password"], "AlicePass1")


# ---------------------------------------------------------------------------
# 2. SSRF & URL Validation
# ---------------------------------------------------------------------------

class TestSSRFValidation(unittest.TestCase):
    def test_blocks_unsafe_schemes_and_internal_targets(self):
        blocked = [
            "file:///etc/passwd",
            "ftp://example.com/file",
            "http://localhost:8000/admin",
            "http://127.0.0.1:5050/crawl",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/internal",
            "http://192.168.1.1/",
            "http://metadata.google.internal/",
            "http://redis:6379/",
            "",
        ]
        for url in blocked:
            ok, _ = security.validate_public_url(url, resolve_dns=False)
            self.assertFalse(ok, f"Expected URL to be blocked: {url}")

    def test_allows_public_https(self):
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 0))]):
            ok, reason = security.validate_public_url("https://example.com/about", resolve_dns=True)
            self.assertTrue(ok, reason)

    def test_blocks_dns_resolving_to_private_ip(self):
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 0))]):
            ok, _ = security.validate_public_url("https://evil.example.com", resolve_dns=True)
            self.assertFalse(ok)

    def test_rate_limiter(self):
        lim = security.SlidingWindowRateLimiter(max_requests=2, window_seconds=60)
        self.assertTrue(lim.allow("k")[0])
        self.assertTrue(lim.allow("k")[0])
        allowed, retry = lim.allow("k")
        self.assertFalse(allowed)
        self.assertGreaterEqual(retry, 1)


# ---------------------------------------------------------------------------
# 3. Admin Endpoint Protection & User Isolation (FastAPI TestClient)
# ---------------------------------------------------------------------------

class TestAdminAndIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from backend import main as app_main
        cls.app_main = app_main
        cls.client = TestClient(app_main.app)

    def _headers(self, user_id: str):
        return {"X-User-Token": auth.create_token(user_id)}

    def test_admin_endpoints_require_auth(self):
        self.assertEqual(self.client.get("/admin/health").status_code, 401)
        self.assertEqual(self.client.get("/admin/test-llm").status_code, 401)
        self.assertEqual(self.client.post("/admin/fix-indexes").status_code, 401)
        self.assertEqual(self.client.get("/admin/test-search").status_code, 401)
        self.assertEqual(self.client.get("/llm/usage").status_code, 401)

    def test_admin_endpoints_block_regular_user(self):
        normal_user = {"user_id": "user_normal1", "username": "bob", "role": "user"}
        with patch.object(auth, "get_user_by_id", return_value=normal_user):
            h = self._headers("user_normal1")
            self.assertEqual(self.client.get("/admin/health", headers=h).status_code, 403)
            self.assertEqual(self.client.get("/admin/test-llm", headers=h).status_code, 403)
            self.assertEqual(self.client.post("/admin/fix-indexes", headers=h).status_code, 403)
            self.assertEqual(self.client.get("/admin/test-search", headers=h).status_code, 403)

    def test_admin_health_hides_secrets(self):
        admin_user = {"user_id": "admin_0001", "username": "root", "role": "admin"}
        with patch.dict(os.environ, {"SERP_API_KEY": "super-secret-serp-key"}), \
             patch.object(auth, "get_user_by_id", return_value=admin_user):
            resp = self.client.get("/admin/health", headers=self._headers("admin_0001"))
        self.assertEqual(resp.status_code, 200)
        body = resp.text
        self.assertNotIn("super-secret", body)
        self.assertNotIn("key_preview", body)

    def test_user_cannot_access_other_users_job(self):
        bob = {"user_id": "user_bob01", "username": "bob", "role": "user"}
        alice_job = {"job_id": "job123", "user_id": "user_alice01", "status": "completed", "results": []}
        with self.app_main.SEARCH_JOBS_LOCK:
            self.app_main.SEARCH_JOBS["job123"] = alice_job
        try:
            with patch.object(auth, "get_user_by_id", return_value=bob):
                r = self.client.get("/search/status/job123", headers=self._headers("user_bob01"))
                self.assertEqual(r.status_code, 403)
        finally:
            with self.app_main.SEARCH_JOBS_LOCK:
                self.app_main.SEARCH_JOBS.pop("job123", None)


# ---------------------------------------------------------------------------
# 4. Firecrawl Client Parsing & SSRF Guard
# ---------------------------------------------------------------------------

class TestFirecrawlClient(unittest.TestCase):
    def test_blocks_private_url(self):
        with patch.dict(os.environ, {"FIRECRAWL_API_KEY": "fc-test"}):
            self.assertIsNone(firecrawl_client.scrape_website("http://127.0.0.1:8080"))

    def test_parses_v2_response(self):
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            "success": True,
            "data": {
                "markdown": "# Acme\nContact: sales@acme.example",
                "html": "<h1>Acme</h1>",
                "metadata": {"sourceURL": "https://acme.example/home"},
            },
        }
        with patch.dict(os.environ, {"FIRECRAWL_API_KEY": "fc-test"}), \
             patch.object(firecrawl_client, "validate_public_url", return_value=(True, "")), \
             patch.object(firecrawl_client.requests, "post", return_value=mock_resp):
            out = firecrawl_client.scrape_website("https://acme.example")
        self.assertIsNotNone(out)
        self.assertEqual(out["page_url"], "https://acme.example/home")
        self.assertEqual(out["source"], "firecrawl")


# ---------------------------------------------------------------------------
# 5. SERP Pagination & Deduplication
# ---------------------------------------------------------------------------

class TestDiscoveryPagination(unittest.TestCase):
    def test_pagination_offset_and_deduplication(self):
        seen_starts = []

        def fake_serp(sq, country_filter="", start=0, num=10):
            seen_starts.append(start)
            return [
                {"title": "Acme Corp", "link": "https://acme.com", "snippet": "LED maker"},
                {"title": "Acme Dup", "link": "https://www.acme.com/about", "snippet": "dup"},
                {"title": "Beta Ltd", "link": "https://beta.com", "snippet": "Electronics"},
            ]

        with patch.object(scraper_google, "SERP_API_KEY", "fake"), \
             patch.object(scraper_google, "GoogleSearch", MagicMock()), \
             patch.object(scraper_google, "_serp_search", side_effect=fake_serp), \
             patch.object(scraper_google, "parallel_enrich", side_effect=lambda c, **kw: c):
            res = scraper_google.google_search("led manufacturer", max_results=5, start=20, max_pages=1)

        self.assertTrue(seen_starts)
        self.assertTrue(all(s == 20 for s in seen_starts))
        self.assertEqual(res["next_start"], 30)
        self.assertEqual(res["error"], "")
        self.assertEqual(res["pages_scanned"], len(seen_starts))
        self.assertEqual(res["candidates_found"], 2)
        self.assertEqual(res["queries_used"], len(seen_starts))
        domains = [c["domain"] for c in res["companies"]]
        self.assertEqual(len(domains), len(set(domains)))

    def test_missing_serp_api_key_reports_clear_error(self):
        with patch.object(scraper_google, "SERP_API_KEY", ""), \
             patch.dict(os.environ, {"SERP_API_KEY": ""}):
            res = scraper_google.google_search("electronics manufacturers mumbai")
        self.assertEqual(res["companies"], [])
        self.assertEqual(res["pages_scanned"], 0)
        self.assertFalse(res["has_more"])
        self.assertIn("SERP_API_KEY", res["error"])

    def test_serp_response_error_raises_and_redacts_key(self):
        fake_client = MagicMock()
        fake_client.return_value.get_dict.return_value = {
            "error": "Invalid API key: secret-key-12345"
        }
        with patch.object(scraper_google, "SERP_API_KEY", "secret-key-12345"), \
             patch.object(scraper_google, "GoogleSearch", fake_client):
            with self.assertRaises(scraper_google.SerpApiError) as ctx:
                scraper_google._serp_search("electronics mumbai")
        self.assertNotIn("secret-key-12345", str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))

    def test_all_serp_calls_failing_returns_error_not_zero_success(self):
        with patch.object(scraper_google, "SERP_API_KEY", "fake"), \
             patch.object(scraper_google, "GoogleSearch", MagicMock()), \
             patch.object(
                 scraper_google,
                 "_serp_search",
                 side_effect=scraper_google.SerpApiError("SerpApi error: quota exceeded"),
             ):
            res = scraper_google.google_search("electronics mumbai")
        self.assertEqual(res["companies"], [])
        self.assertEqual(res["pages_scanned"], 0)
        self.assertFalse(res["has_more"])
        self.assertGreater(res["serp_errors"], 0)
        self.assertIn("quota exceeded", res["error"])

    def test_genuine_empty_results_has_no_error_and_counts_pages(self):
        with patch.object(scraper_google, "SERP_API_KEY", "fake"), \
             patch.object(scraper_google, "GoogleSearch", MagicMock()), \
             patch.object(scraper_google, "_serp_search", return_value=[]):
            res = scraper_google.google_search("very niche nonexistent term xyz")
        self.assertEqual(res["error"], "")
        self.assertEqual(res["companies"], [])
        self.assertEqual(res["candidates_found"], 0)
        self.assertGreater(res["pages_scanned"], 0)
        self.assertFalse(res["has_more"])

    def test_run_discovery_raises_on_google_search_error(self):
        from backend import main as app_main
        with patch.object(app_main, "_write_search_state"), \
             patch.object(app_main, "_existing_domains_for_query", return_value=set()), \
             patch.object(
                 app_main,
                 "google_search",
                 return_value={
                     "companies": [], "next_start": 0, "has_more": False,
                     "pages_scanned": 0, "error": "SERP_API_KEY is not configured",
                 },
             ):
            with self.assertRaises(RuntimeError) as ctx:
                app_main._run_discovery("electronics mumbai", user_id="u1")
        self.assertIn("SERP_API_KEY", str(ctx.exception))

    def test_search_start_fails_fast_when_serp_key_missing(self):
        from backend import main as app_main
        client = TestClient(app_main.app)
        user = {"user_id": "user_search1", "username": "alice", "role": "user"}
        with patch.object(auth, "get_user_by_id", return_value=user), \
             patch.object(scraper_google, "SERP_API_KEY", ""), \
             patch.dict(os.environ, {"SERP_API_KEY": ""}):
            resp = client.post(
                "/search/start",
                params={"query": "electronics manufacturers mumbai"},
                headers={"X-User-Token": auth.create_token("user_search1")},
            )
        self.assertEqual(resp.status_code, 503)
        self.assertIn("SERP_API_KEY", resp.json()["detail"])


# ---------------------------------------------------------------------------
# 6. LLM Fallback, Invalid JSON, & Groq Tool Calling
# ---------------------------------------------------------------------------

class TestLLMAndTools(unittest.TestCase):
    def setUp(self):
        llm._PROVIDER_DEAD.clear()
        llm.reset_usage_stats()

    def test_invalid_json_falls_back_to_rule_based(self):
        with patch.object(llm, "_get_provider", return_value=("groq", llm._PROVIDERS["groq"])), \
             patch.object(llm, "_call_llm", return_value="not valid json at all"):
            out = llm.validate_and_analyse(
                "led manufacturer", "Bright LED", "https://bright.example",
                "We manufacture LED lighting products in Mumbai, India."
            )
        self.assertEqual(out["channel_type"], "Manufacturer")
        self.assertEqual(out["industry"], "Electronics")

    def test_provider_fallback(self):
        def fake_post(url, headers=None, json=None, timeout=30):
            resp = MagicMock()
            if "groq.com" in url:
                resp.status_code = 401
                resp.raise_for_status.side_effect = Exception("401")
                return resp
            resp.status_code = 200
            resp.raise_for_status.return_value = None
            resp.json.return_value = {
                "choices": [{"message": {"content": "fallback ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }
            return resp

        env = {"LLM_PROVIDER": "groq", "GROQ_API_KEY": "bad", "OPENROUTER_API_KEY": "ok", "DEEPSEEK_API_KEY": "", "GROK_API_KEY": ""}
        with patch.dict(os.environ, env), patch.object(llm.requests, "post", side_effect=fake_post):
            text = llm._call_llm([{"role": "user", "content": "hi"}], retries=1)
        self.assertEqual(text, "fallback ok")
        self.assertTrue(llm._PROVIDER_DEAD.get("groq"))

    def test_groq_tool_loop_executes_tool_and_returns_final_answer(self):
        call_responses = [
            (
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "verify_contact",
                                "arguments": json.dumps({"email": "bad-email"}),
                            },
                        }
                    ],
                },
                "groq",
                "openai/gpt-oss-20b",
            ),
            (
                {"role": "assistant", "content": "That email has an invalid format."},
                "groq",
                "openai/gpt-oss-20b",
            ),
        ]
        with patch.object(llm, "_call_llm_raw", side_effect=call_responses):
            res = llm.run_tool_loop(
                messages=[{"role": "user", "content": "check bad-email"}],
                tools=ai_tools.TOOL_SCHEMAS,
                tool_executor=lambda n, a: ai_tools.execute_tool(n, a),
                max_iterations=3,
            )
        self.assertEqual(res["iterations"], 2)
        self.assertEqual(len(res["tool_calls_made"]), 1)
        self.assertEqual(res["tool_calls_made"][0]["tool"], "verify_contact")
        self.assertIn("invalid", res["content"].lower())

    def test_save_lead_requires_auth(self):
        with self.assertRaises(PermissionError):
            ai_tools.execute_tool("save_lead", {"company": "Acme"}, user=None)

    def test_tool_rejects_unknown_name(self):
        with self.assertRaises(ValueError):
            ai_tools.execute_tool("exec_shell", {"cmd": "ls"})

    def test_dynamic_groq_model_and_provider_health(self):
        llm.reset_provider_health()
        env = {
            "LLM_PROVIDER": "groq",
            "GROQ_API_KEY": "gsk_super_secret_test",
            "GROQ_MODEL": "qwen/qwen3.8-27b",
            "DEEPSEEK_API_KEY": "",
            "GROK_API_KEY": "",
            "OPENROUTER_API_KEY": "",
        }
        with patch.dict(os.environ, env):
            active = llm.get_active_provider()
            all_p = llm.get_all_providers()
        self.assertEqual(active["provider"], "groq")
        self.assertEqual(active["model"], "qwen/qwen3.8-27b")
        self.assertNotIn("gsk_super_secret_test", json.dumps(all_p))
        self.assertTrue(all_p["groq"]["available"])
        self.assertFalse(all_p["deepseek"]["available"])

    def test_rate_limit_429_retries_and_falls_back(self):
        llm.reset_provider_health()
        attempts = []

        def fake_post(url, headers=None, json=None, timeout=30):
            attempts.append(url)
            resp = MagicMock()
            if "groq.com" in url:
                resp.status_code = 429
                resp.headers = {"Retry-After": "0.1"}
                return resp
            resp.status_code = 200
            resp.raise_for_status.return_value = None
            resp.json.return_value = {
                "choices": [{"message": {"content": "from fallback"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            }
            return resp

        env = {
            "LLM_PROVIDER": "groq",
            "GROQ_API_KEY": "gsk_test",
            "OPENROUTER_API_KEY": "or_test",
            "DEEPSEEK_API_KEY": "",
            "GROK_API_KEY": "",
        }
        with patch.dict(os.environ, env), \
             patch.object(llm.requests, "post", side_effect=fake_post), \
             patch.object(llm.time, "sleep"):
            out = llm._call_llm([{"role": "user", "content": "hi"}], retries=2)
        self.assertEqual(out, "from fallback")
        self.assertEqual(sum("groq.com" in u for u in attempts), 2)
        self.assertEqual(llm._PROVIDER_HEALTH["groq"]["last_status"], 429)

    def test_404_model_error_recorded_and_falls_back(self):
        llm.reset_provider_health()

        def fake_post(url, headers=None, json=None, timeout=30):
            resp = MagicMock()
            if "openrouter.ai" in url:
                resp.status_code = 404
                return resp
            resp.status_code = 200
            resp.raise_for_status.return_value = None
            resp.json.return_value = {
                "choices": [{"message": {"content": "groq ok"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            }
            return resp

        env = {
            "LLM_PROVIDER": "openrouter",
            "OPENROUTER_API_KEY": "or_test",
            "OPENROUTER_MODEL": "retired/model",
            "GROQ_API_KEY": "gsk_test",
            "DEEPSEEK_API_KEY": "",
            "GROK_API_KEY": "",
        }
        with patch.dict(os.environ, env), patch.object(llm.requests, "post", side_effect=fake_post):
            out = llm._call_llm([{"role": "user", "content": "hi"}], retries=1)
        self.assertEqual(out, "groq ok")
        self.assertEqual(llm._PROVIDER_HEALTH["openrouter"]["last_status"], 404)
        self.assertIn("retired/model", llm._PROVIDER_HEALTH["openrouter"]["last_error"])

    def test_missing_all_keys_gives_clear_error(self):
        llm.reset_provider_health()
        env = {"GROQ_API_KEY": "", "DEEPSEEK_API_KEY": "", "GROK_API_KEY": "", "OPENROUTER_API_KEY": ""}
        with patch.dict(os.environ, env):
            active = llm.get_active_provider()
            with self.assertRaises(RuntimeError) as ctx:
                llm._call_llm([{"role": "user", "content": "hi"}])
        self.assertEqual(active["provider"], "none")
        self.assertIn("GROQ_API_KEY", str(ctx.exception))

    def test_sanitize_llm_error_redacts_secrets(self):
        raw = "Failed with Bearer gsk_secret123 and key gsk_secret123"
        clean = llm._sanitize_llm_error(raw, "gsk_secret123")
        self.assertNotIn("gsk_secret123", clean)
        self.assertIn("[REDACTED]", clean)

    def test_search_strategy_falls_back_when_llm_unavailable(self):
        from backend import search_strategy
        with patch.object(llm, "_get_provider", return_value=(None, None)):
            qs = search_strategy.generate_search_queries("LED manufacturers", country="india")
        self.assertGreaterEqual(len(qs), 3)


# ---------------------------------------------------------------------------
# 7. Honest Contact Verification
# ---------------------------------------------------------------------------

class TestVerifier(unittest.TestCase):
    def test_email_invalid_and_disposable(self):
        self.assertEqual(verifier.verify_email("not-an-email")["status"], verifier.EMAIL_INVALID_FORMAT)
        self.assertEqual(verifier.verify_email("a@mailinator.com")["status"], verifier.EMAIL_RISKY)

    def test_email_mx_is_not_claimed_provider_verified(self):
        with patch.object(verifier, "_get_mx_record", return_value="mail.example.com"), \
             patch.object(verifier, "_third_party_email_verify", return_value=None):
            res = verifier.verify_email("sales@example.com")
        self.assertEqual(res["status"], verifier.EMAIL_DOMAIN_MX_VALID)
        self.assertNotEqual(res["status"], verifier.EMAIL_PROVIDER_VERIFIED)
        self.assertIn("NOT confirmed", res["note"])

    def test_phone_format_vs_invalid(self):
        valid = verifier.verify_phone("+919876543210")
        self.assertEqual(valid["status"], verifier.PHONE_FORMAT_VALID)
        self.assertNotEqual(valid["status"], verifier.PHONE_CARRIER_VERIFIED)
        invalid = verifier.verify_phone("123")
        self.assertEqual(invalid["status"], verifier.PHONE_INVALID_FORMAT)


# ---------------------------------------------------------------------------
# 8. Compliance Status Handling
# ---------------------------------------------------------------------------

class TestCompliance(unittest.TestCase):
    def test_portal_timeout_is_inconclusive_not_violation(self):
        with patch.object(cert_checker._SESSION, "get", side_effect=cert_checker.requests.Timeout("timeout")):
            res = cert_checker.check_bis("Acme Electronics Pvt Ltd")
        self.assertEqual(res["status"], cert_checker.STATUS_INCONCLUSIVE)
        self.assertIsNone(res["certified"])

    def test_non_indian_company_is_not_applicable(self):
        res = cert_checker.check_company_compliance("Global Corp", country="USA")
        self.assertEqual(res["bis"]["status"], cert_checker.STATUS_NOT_APPLICABLE)
        self.assertEqual(res["compliance_gaps"], [])

    def test_opportunity_assessment_separates_applicability(self):
        opps = cert_checker.assess_regulatory_opportunities(
            "SolarTech Importers",
            industry="Electronics",
            channel_type="Importer",
            country="India",
            checks={"bis": {"status": cert_checker.STATUS_NOT_FOUND}},
        )
        services = {o["service"] for o in opps}
        self.assertIn("BIS Certification", services)
        self.assertIn("EPR Registration", services)
        self.assertIn("DGFT / IEC Consulting", services)


# ---------------------------------------------------------------------------
# 9. Explainable Lead Scoring
# ---------------------------------------------------------------------------

class TestLeadScoring(unittest.TestCase):
    def test_score_breakdown_present_and_normalized(self):
        c = {
            "company": "Solar LED India",
            "website": "https://solarled.example",
            "active_website": "https://solarled.example",
            "scraped_urls": ["https://solarled.example", "https://solarled.example/about"],
            "crawl_provider": "firecrawl",
            "content": "We are a leading LED lighting manufacturer exporting to Europe and USA. " * 20,
            "channel_type": "Manufacturer",
            "industry_detected": "Electronics",
            "email": "sales@solarled.example",
            "phone": "+919876543210",
            "export_markets": ["Europe", "USA"],
            "city": "Pune",
            "country_detected": "India",
        }
        scored = scraper_google._score("LED lighting manufacturer India", c)
        self.assertGreaterEqual(scored["lead_score_100"], 0)
        self.assertLessEqual(scored["lead_score_100"], 100)
        self.assertAlmostEqual(scored["final_score"], scored["lead_score_100"] / 100.0, places=2)
        self.assertIn("industry_relevance", scored["score_breakdown"])
        self.assertEqual(sum(v["weight"] for v in scored["score_breakdown"].values()), 100)


# ---------------------------------------------------------------------------
# 10. MongoDB Job Persistence & Ownership
# ---------------------------------------------------------------------------

class TestJobStore(unittest.TestCase):
    def test_load_job_for_user_enforces_ownership(self):
        with patch.object(job_store, "load_job", return_value={"job_id": "j1", "user_id": "owner"}):
            with self.assertRaises(PermissionError):
                job_store.load_job_for_user("j1", {"user_id": "intruder", "role": "user"})
            admin_view = job_store.load_job_for_user("j1", {"user_id": "adm", "role": "admin"})
            self.assertEqual(admin_view["job_id"], "j1")

    def test_create_job_sets_defaults(self):
        fake_col = MagicMock()
        with patch.object(job_store, "jobs_collection", fake_col):
            doc = job_store.create_job({"job_id": "j99", "user_id": "u1", "query": "led"})
        self.assertEqual(doc["status"], "queued")
        self.assertEqual(doc["attempts"], 0)
        fake_col.update_one.assert_called_once()

    def test_upsert_job_persists_even_when_not_in_memory(self):
        """Worker processes do not share SEARCH_JOBS with the API process."""
        from backend import main as app_main
        with app_main.SEARCH_JOBS_LOCK:
            app_main.SEARCH_JOBS.pop("worker_job_1", None)
        with patch.object(app_main, "update_job_fields") as mock_upd:
            app_main._upsert_job("worker_job_1", status="completed", saved_total=4)
        mock_upd.assert_called_once()
        kwargs = mock_upd.call_args.kwargs
        self.assertEqual(kwargs["status"], "completed")
        self.assertEqual(kwargs["saved_total"], 4)
        self.assertIn("heartbeat_at", kwargs)

    def test_worker_mode_reads_mongodb_over_stale_memory(self):
        from backend import main as app_main
        user = {"user_id": "u1", "role": "user"}
        stale_mem = {"job_id": "jw2", "user_id": "u1", "status": "queued", "results": []}
        fresh_db = {"job_id": "jw2", "user_id": "u1", "status": "completed", "saved_total": 7}
        with app_main.SEARCH_JOBS_LOCK:
            app_main.SEARCH_JOBS["jw2"] = stale_mem
        try:
            with patch.object(app_main, "JOB_EXECUTION_MODE", "worker"), \
                 patch.object(app_main, "load_job_for_user", return_value=fresh_db):
                payload = app_main._get_job_payload("jw2", user)
            self.assertEqual(payload["status"], "completed")
            self.assertEqual(payload["saved_total"], 7)
        finally:
            with app_main.SEARCH_JOBS_LOCK:
                app_main.SEARCH_JOBS.pop("jw2", None)

    def test_annotate_job_health_flags_stale_queued_job(self):
        from backend import main as app_main
        old = datetime.now(timezone.utc) - timedelta(minutes=5)
        info = app_main._annotate_job_health({"status": "queued", "created_at": old})
        self.assertTrue(info["stale"])
        self.assertIn("worker", info["warning"].lower())

    def test_start_search_worker_mode_requires_mongodb(self):
        from backend import main as app_main
        client = TestClient(app_main.app)
        user = {"user_id": "user_w1", "username": "alice", "role": "user"}
        with patch.object(auth, "get_user_by_id", return_value=user), \
             patch.object(scraper_google, "SERP_API_KEY", "fake"), \
             patch.object(scraper_google, "GoogleSearch", MagicMock()), \
             patch.object(app_main, "JOB_EXECUTION_MODE", "worker"), \
             patch.object(job_store, "jobs_collection", None):
            resp = client.post(
                "/search/start",
                params={"query": "electronics mumbai"},
                headers={"X-User-Token": auth.create_token("user_w1")},
            )
        self.assertEqual(resp.status_code, 503)
        self.assertIn("MongoDB", resp.json()["detail"])

    def test_run_discovery_job_persists_failure_for_worker(self):
        from backend import main as app_main
        with patch.object(app_main, "_run_discovery", side_effect=RuntimeError("SerpApi error: quota exceeded")), \
             patch.object(app_main, "update_job_fields") as mock_upd:
            app_main._run_discovery_job("wfail1", "led", False, False, "india", False, "u1", 0)
        statuses = [c.kwargs.get("status") for c in mock_upd.call_args_list]
        self.assertIn("running", statuses)
        self.assertEqual(statuses[-1], "failed")
        self.assertIn("quota exceeded", mock_upd.call_args_list[-1].kwargs.get("error", ""))


if __name__ == "__main__":
    unittest.main()

