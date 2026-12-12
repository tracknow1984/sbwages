"""Synthetic integration coverage for SMS-first onboarding invitations.

Every account and document is created in a temporary test database. These tests
do not send messages or use real employee information.
"""
import hashlib
import io
import json
import re
import sqlite3
import time
from unittest import TestCase
from unittest.mock import patch

from reportlab.pdfgen import canvas
from werkzeug.security import check_password_hash

import employee_induction as induction
import test_app as fixtures


class OnboardingSmsTests(TestCase):
    setUp = fixtures.AppTests.setUp
    tearDown = fixtures.AppTests.tearDown
    post = fixtures.AppTests.post
    login = fixtures.AppTests.login
    add = fixtures.AppTests.add
    query = fixtures.AppTests.query

    def values(self, username="sms-alex"):
        return {
            "first_name": "Alex", "last_name": "Example", "username": username,
            "working_state": "VIC", "business_role": "driver",
            "role_title": "HR Driver and Warehouse Coordinator",
            "employment_type": "permanent_full_time", "location": "Melbourne",
            "start_date": "2026-12-14", "rate": "35.00", "ordinary_hours": "38",
            "supervisor": "Example Supervisor", "site_address": "10 Example Road",
            "start_time": "08:00",
        }

    def latest(self, invitation_id):
        return self.query("SELECT * FROM onboarding_sms_invitations WHERE id=?", (invitation_id,))[0]

    def token_from(self, response):
        tokens = re.findall(r"/onboarding/start/([A-Za-z0-9_-]+)", response.text)
        self.assertTrue(tokens, response.text[:2000])
        return tokens[0]

    def stage(self, username="sms-alex"):
        response = self.post("/admin/onboarding/sms/new", self.values(username))
        self.assertEqual(response.status_code, 200, response.text[:2000])
        rows = self.query("SELECT * FROM onboarding_sms_invitations WHERE username=?", (username,))
        self.assertEqual(len(rows), 1)
        return rows[0], self.token_from(response), response

    def claim(self, token, **overrides):
        values = {"email": "alex.sms@example.com", "password": "synthetic-sms-password",
                  "confirm_password": "synthetic-sms-password"}
        return self.post("/onboarding/start/" + token, values | overrides)

    def install_handbook(self):
        output = io.BytesIO()
        pdf = canvas.Canvas(output)
        pdf.drawString(40, 740, "Synthetic current employee handbook")
        pdf.save()
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT OR IGNORE INTO handbook_editions VALUES(?,?,?,?)",
                         (induction.EDITION, output.getvalue(), "[]", induction.TERMS))

    def test_stage_has_no_fake_email_or_account_and_link_is_private_hashed_and_24_hours(self):
        before = len(self.query("SELECT id FROM users"))
        issued_at = int(time.time())
        with patch("onboarding_sms.time.time", return_value=issued_at), \
             patch("smtplib.SMTP") as smtp, patch("smtplib.SMTP_SSL") as smtp_ssl:
            record, token, response = self.stage()
            smtp.assert_not_called()
            smtp_ssl.assert_not_called()
        self.assertEqual(record["status"], "pending")
        self.assertEqual(record["expires_at"], issued_at + 86_400)
        self.assertEqual(record["token_hash"], hashlib.sha256(token.encode()).hexdigest())
        self.assertGreaterEqual(len(token), 40)
        self.assertEqual(len(self.query("SELECT id FROM users")), before)
        self.assertFalse(self.query("SELECT * FROM employee_onboardings"))
        payload = json.loads(record["payload_json"])
        self.assertNotIn("email", payload)
        self.assertNotIn("password", payload)
        self.assertEqual(payload["rate_cents"], 3500)
        self.assertNotIn(token, json.dumps(dict(record)))
        audit = json.dumps([dict(row) for row in self.query("SELECT * FROM onboarding_sms_audit")])
        self.assertNotIn(token, audit)
        detail = self.client.get(f'/admin/onboarding/sms/{record["id"]}')
        self.assertEqual(detail.status_code, 200)
        self.assertNotIn(token, detail.text)
        self.assertEqual(self.client.get("/admin/onboarding/sms").status_code, 200)
        self.assertIn("24", response.text)

    def test_admin_routes_and_public_claim_require_correct_authority_and_csrf(self):
        self.assertEqual(self.client.post("/admin/onboarding/sms/new", data=self.values()).status_code, 400)
        self.assertFalse(self.query("SELECT * FROM onboarding_sms_invitations"))
        record, token, _ = self.stage()
        with self.subTest("signed-in admin cannot claim another employee account"):
            self.assertEqual(self.claim(token).status_code, 409)
            self.assertFalse(self.query("SELECT id FROM users WHERE username='sms-alex'"))
        for action in ("regenerate", "revoke"):
            self.assertEqual(self.client.post(f'/admin/onboarding/sms/{record["id"]}/{action}',
                                             data={"revision": record["revision"]}).status_code, 400)
        self.add("ordinary-employee")
        self.post("/logout")
        self.login("ordinary-employee", "test-staff-password")
        for path in ("/admin/onboarding/sms", "/admin/onboarding/sms/new",
                     f'/admin/onboarding/sms/{record["id"]}'):
            self.assertEqual(self.client.get(path).status_code, 403)
        self.assertEqual(self.post("/admin/onboarding/sms/new", self.values("another")).status_code, 403)
        for action in ("regenerate", "revoke"):
            self.assertEqual(self.post(f'/admin/onboarding/sms/{record["id"]}/{action}',
                                      {"revision": record["revision"]}).status_code, 403)
        self.post("/logout")
        self.assertEqual(self.client.get("/admin/onboarding/sms").status_code, 302)
        response = self.client.post("/onboarding/start/" + token, data={
            "email": "alex.sms@example.com", "password": "synthetic-sms-password",
            "confirm_password": "synthetic-sms-password"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.latest(record["id"])["status"], "pending")

    def test_sms_link_previews_never_consume_the_invitation_or_create_an_account(self):
        record, token, _ = self.stage()
        preview_client = self.app.test_client()
        before_users = len(self.query("SELECT id FROM users"))
        before_audit = len(self.query("SELECT id FROM onboarding_sms_audit"))
        for method in ("HEAD", "GET", "GET"):
            response = preview_client.open("/onboarding/start/" + token, method=method)
            self.assertEqual(response.status_code, 200)
            current = self.latest(record["id"])
            self.assertEqual(current["status"], "pending")
            self.assertEqual(current["revision"], record["revision"])
            self.assertEqual(current["expires_at"], record["expires_at"])
            self.assertEqual(current["token_hash"], record["token_hash"])
        self.assertEqual(len(self.query("SELECT id FROM users")), before_users)
        self.assertFalse(self.query("SELECT id FROM employee_onboardings"))
        self.assertEqual(len(self.query("SELECT id FROM onboarding_sms_audit")), before_audit)
        self.post("/logout")
        self.assertEqual(self.claim(token).status_code, 200)
        self.assertEqual(self.latest(record["id"])["status"], "claimed")

    def test_employee_claim_creates_fixed_identity_and_keeps_operational_access_gated(self):
        self.install_handbook()
        record, token, _ = self.stage()
        self.post("/logout")
        self.assertEqual(self.client.get("/onboarding/start/" + token).status_code, 200)
        with patch("smtplib.SMTP") as smtp, patch("smtplib.SMTP_SSL") as smtp_ssl:
            response = self.claim(token, first_name="Changed", last_name="Identity", username="admin",
                                  role="admin", business_role="manager", rate="999", working_state="QLD")
            smtp.assert_not_called()
            smtp_ssl.assert_not_called()
        self.assertEqual(response.status_code, 200, response.text[:2000])
        self.assertEqual(response.request.path, "/employee/login")
        person = self.query("SELECT * FROM users WHERE username='sms-alex'")[0]
        self.assertEqual((person["first_name"], person["last_name"]), ("Alex", "Example"))
        self.assertEqual((person["role"], person["business_role"], person["working_state"]),
                         ("employee", "driver", "VIC"))
        self.assertEqual(person["rate_cents"], 3500)
        self.assertEqual(person["email"], "alex.sms@example.com")
        self.assertTrue(check_password_hash(person["password_hash"], "synthetic-sms-password"))
        onboarding = self.query("SELECT * FROM employee_onboardings WHERE user_id=?", (person["id"],))[0]
        self.assertEqual(onboarding["status"], "in_progress")
        self.assertEqual(onboarding["rate_cents"], 3500)
        self.assertEqual(onboarding["role_title"], "HR Driver and Warehouse Coordinator")
        claimed = self.latest(record["id"])
        self.assertEqual(claimed["status"], "claimed")
        self.assertEqual(claimed["claimed_user_id"], person["id"])
        self.assertEqual(claimed["onboarding_id"], onboarding["id"])
        self.assertEqual(self.client.get("/onboarding/start/" + token).status_code, 400)
        self.assertEqual(self.claim(token).status_code, 400)
        self.assertEqual(len(self.query("SELECT id FROM employee_onboardings")), 1)
        audit = json.dumps([dict(row) for row in self.query("SELECT * FROM onboarding_sms_audit")])
        self.assertNotIn(token, audit)
        self.assertNotIn("synthetic-sms-password", audit)
        self.assertNotIn("alex.sms@example.com", audit)
        landing = self.login("sms-alex", "synthetic-sms-password")
        self.assertEqual(landing.request.path, "/employee/onboarding")
        self.assertEqual(self.client.get("/employee/dashboard").status_code, 302)
        blocked = self.client.get("/employee/timesheet", headers={"Accept": "application/json"})
        self.assertEqual(blocked.status_code, 428)
        self.assertEqual(self.client.get("/admin/onboarding").status_code, 302)
        self.assertEqual(self.client.get("/employee/onboarding?step=documents").status_code, 200)
        handbook = self.client.get(f'/onboarding/{onboarding["id"]}/handbook.pdf')
        self.assertEqual(handbook.status_code, 200)
        self.assertTrue(handbook.data.startswith(b"%PDF"))
        induction_page = self.client.get("/employee/onboarding/induction", follow_redirects=True)
        self.assertEqual(induction_page.status_code, 200)
        self.assertEqual(induction_page.request.path, "/employee/induction")

    def test_invalid_claims_leave_invitation_pending_and_can_be_corrected(self):
        record, token, _ = self.stage()
        self.post("/logout")
        for values in ({"email": "not-an-email"}, {"email": ""},
                       {"password": "short", "confirm_password": "short"},
                       {"confirm_password": "different-password"},
                       {"password": "x" * 201, "confirm_password": "x" * 201}):
            with self.subTest(values=list(values)):
                response = self.claim(token, **values)
                self.assertEqual(response.status_code, 400)
                self.assertFalse(self.query("SELECT id FROM users WHERE username='sms-alex'"))
                self.assertFalse(self.query("SELECT id FROM employee_onboardings"))
                self.assertEqual(self.latest(record["id"])["status"], "pending")
        self.assertEqual(self.claim(token).status_code, 200)
        self.assertEqual(self.latest(record["id"])["status"], "claimed")

    def test_duplicate_email_does_not_take_over_existing_account_and_is_retryable(self):
        existing, _ = self.add("existing-person")
        record, token, _ = self.stage()
        self.post("/logout")
        response = self.claim(token, email="EXISTING-PERSON@example.com")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.latest(record["id"])["status"], "pending")
        self.assertFalse(self.query("SELECT id FROM users WHERE username='sms-alex'"))
        self.assertFalse(self.query("SELECT id FROM employee_onboardings"))
        unchanged = self.query("SELECT * FROM users WHERE id=?", (existing["id"],))[0]
        self.assertEqual(unchanged["password_hash"], existing["password_hash"])
        self.assertEqual(self.claim(token, email="distinct-person@example.com").status_code, 200)
        self.assertEqual(self.latest(record["id"])["status"], "claimed")

    def test_duplicate_usernames_are_rejected_at_staging_and_after_a_race(self):
        record, token, _ = self.stage()
        duplicate = self.post("/admin/onboarding/sms/new", self.values())
        self.assertEqual(duplicate.status_code, 400)
        self.assertEqual(len(self.query("SELECT * FROM onboarding_sms_invitations")), 1)
        existing, _ = self.add("sms-alex")
        self.post("/logout")
        response = self.claim(token)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.latest(record["id"])["status"], "pending")
        self.assertFalse(self.query("SELECT id FROM employee_onboardings"))
        self.assertEqual(self.query("SELECT password_hash FROM users WHERE id=?", (existing["id"],))[0][0],
                         existing["password_hash"])

    def test_token_is_valid_until_exact_expiry_and_cannot_create_account_afterwards(self):
        record, token, _ = self.stage()
        self.post("/logout")
        with patch("onboarding_sms.time.time", return_value=record["expires_at"] - 1):
            self.assertEqual(self.client.get("/onboarding/start/" + token).status_code, 200)
        with patch("onboarding_sms.time.time", return_value=record["expires_at"]):
            self.assertEqual(self.client.get("/onboarding/start/" + token).status_code, 400)
            self.assertEqual(self.claim(token).status_code, 400)
        self.assertFalse(self.query("SELECT id FROM users WHERE username='sms-alex'"))
        self.assertEqual(self.latest(record["id"])["status"], "pending")
        self.assertEqual(self.client.get("/onboarding/start/not-a-valid-token").status_code, 400)

    def test_regeneration_replaces_token_rejects_stale_admin_and_revocation_blocks_claim(self):
        record, token, _ = self.stage()
        base = f'/admin/onboarding/sms/{record["id"]}'
        response = self.post(base + "/regenerate", {"revision": record["revision"]})
        self.assertEqual(response.status_code, 200)
        replacement = self.token_from(response)
        self.assertNotEqual(token, replacement)
        self.assertEqual(self.client.get("/onboarding/start/" + token).status_code, 400)
        fresh = self.latest(record["id"])
        self.assertGreater(fresh["revision"], record["revision"])
        self.assertEqual(self.post(base + "/regenerate", {"revision": record["revision"]}).status_code, 409)
        self.assertEqual(self.latest(record["id"])["token_hash"], fresh["token_hash"])
        self.assertEqual(self.post(base + "/revoke", {"revision": fresh["revision"]}).status_code, 200)
        self.assertEqual(self.latest(record["id"])["status"], "revoked")
        self.post("/logout")
        self.assertEqual(self.client.get("/onboarding/start/" + replacement).status_code, 400)
        self.assertEqual(self.claim(replacement).status_code, 400)
        self.assertFalse(self.query("SELECT id FROM users WHERE username='sms-alex'"))

    def test_staged_identity_is_immutable_and_claimed_invites_cannot_be_reissued(self):
        record, token, _ = self.stage()
        with sqlite3.connect(self.path) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE onboarding_sms_invitations SET payload_json='{}' WHERE id=?", (record["id"],))
        self.post("/logout")
        self.assertEqual(self.claim(token).status_code, 200)
        self.login("admin", "test-admin-password", "admin")
        claimed = self.latest(record["id"])
        for action in ("regenerate", "revoke"):
            self.assertEqual(self.post(f'/admin/onboarding/sms/{record["id"]}/{action}',
                                      {"revision": claimed["revision"]}).status_code, 409)
        self.assertEqual(self.latest(record["id"])["status"], "claimed")
