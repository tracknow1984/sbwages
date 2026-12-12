"""Integration checks for private, persisted employee onboarding.

All people, documents and signatures in this suite are synthetic fixtures in
temporary SQLite databases. No messages are delivered by these tests.
"""
import hashlib
import io
import json
import re
import secrets
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

from reportlab.pdfgen import canvas

from app import create_app
import employee_induction as induction
import test_app as fixtures


class EmployeeOnboardingTests(TestCase):
    setUp = fixtures.AppTests.setUp
    tearDown = fixtures.AppTests.tearDown
    post = fixtures.AppTests.post
    login = fixtures.AppTests.login
    add = fixtures.AppTests.add
    query = fixtures.AppTests.query

    def setup_values(self, username="onboard-alex"):
        return {
            "first_name": "Alex", "last_name": "Example",
            "email": username + "@example.com", "username": username,
            "working_state": "VIC", "business_role": "driver",
            "role_title": "HR Driver and Warehouse Coordinator",
            "employment_type": "permanent_full_time", "location": "Melbourne",
            "start_date": "2026-12-14", "rate": "35.00", "ordinary_hours": "38",
            "supervisor": "Example Supervisor", "site_address": "10 Example Road, Melbourne VIC 3000",
            "start_time": "08:00",
        }

    def enrol(self, username="alex", existing=True):
        data = self.setup_values(username)
        if existing:
            person, _ = self.add(username)
            with sqlite3.connect(self.path) as conn:
                conn.execute("UPDATE users SET business_role='driver',working_state='VIC' WHERE id=?", (person["id"],))
            data["existing_user_id"] = str(person["id"])
        response = self.post("/admin/onboarding/new", data)
        rows = self.query("SELECT o.* FROM employee_onboardings o JOIN users u ON u.id=o.user_id WHERE u.username=?", (username,))
        self.assertEqual(len(rows), 1, response.text[:2000])
        return rows[0], response

    def latest(self, onboarding_id):
        return self.query("SELECT * FROM employee_onboardings WHERE id=?", (onboarding_id,))[0]

    def save(self, record, values):
        data = {"revision": str(self.latest(record["id"])["revision"])} | values
        return self.post("/employee/onboarding", data)

    def sign_in_employee(self, username="alex"):
        self.post("/logout")
        return self.login(username, "test-staff-password")

    def sign_in_admin(self):
        self.post("/logout")
        return self.login("admin", "test-admin-password", "admin")

    def pdf(self, text="Fixture onboarding document"):
        output = io.BytesIO()
        doc = canvas.Canvas(output)
        doc.drawString(40, 740, text)
        doc.save()
        return output.getvalue()

    def install_handbook(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT OR IGNORE INTO handbook_editions VALUES(?,?,?,?)",
                         (induction.EDITION, self.pdf("Fixture employee handbook"), "[]", induction.TERMS))

    def details(self, **overrides):
        data = {
            "action": "save_details", "preferred_name": "Alex",
            "email": "alex@example.com", "mobile": "0400000000",
            "address": "10 Example Street", "suburb": "Melbourne", "state": "VIC", "postcode": "3000",
            "emergency_name": "Casey Example", "emergency_relationship": "Family",
            "emergency_phone": "0400000001", "emergency_email": "casey@example.com",
            "account_name": "Alex Example", "bsb": "000000", "account_number": "123456789",
            "super_choice": "employer_followup", "super_fund": "", "super_member": "",
        }
        return data | overrides

    def licences(self, **overrides):
        data = {
            "action": "save_licences", "licence_number": "TEST-HR-001", "licence_state": "VIC",
            "licence_expiry": (date.today() + timedelta(days=730)).isoformat(), "licence_class": "HR",
            "licence_restrictions": "Fixture restriction", "forklift_number": "TEST-LF-001",
            "forklift_expiry": (date.today() + timedelta(days=365)).isoformat(), "other_training": "Fixture training",
        }
        return data | overrides

    def test_creation_is_private_and_existing_staff_are_unaffected(self):
        untouched, _ = self.add("untouched")
        record, response = self.enrol()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(record["status"], "in_progress")
        self.assertEqual(len(self.query("SELECT * FROM employee_onboardings")), 1)
        landing = self.sign_in_employee()
        self.assertEqual(landing.request.path, "/employee/onboarding")
        blocked = self.client.get("/employee/dashboard")
        self.assertEqual(blocked.status_code, 302)
        self.assertIn("/employee/onboarding", blocked.location)
        blocked_json = self.client.get("/employee/timesheet", headers={"Accept": "application/json"})
        self.assertEqual(blocked_json.status_code, 428)
        self.assertNotEqual(self.client.get(f'/admin/onboarding/{record["id"]}').status_code, 200)
        self.post("/logout")
        ordinary = self.login("untouched", "test-staff-password")
        self.assertEqual(ordinary.request.path, "/employee/dashboard")
        self.assertFalse(self.query("SELECT 1 FROM employee_onboardings WHERE user_id=?", (untouched["id"],)))

    def test_setup_requires_admin_and_csrf(self):
        response = self.client.post("/admin/onboarding/new", data=self.setup_values())
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.query("SELECT * FROM employee_onboardings"))
        self.add()
        self.sign_in_employee()
        response = self.post("/admin/onboarding/new", self.setup_values())
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.query("SELECT * FROM employee_onboardings"))
        self.post("/logout")
        self.assertEqual(self.client.get("/admin/onboarding").status_code, 302)
        self.assertEqual(self.client.get("/employee/onboarding").status_code, 302)

    def test_duplicate_enrolment_does_not_replace_saved_record(self):
        record, _ = self.enrol()
        response = self.post("/admin/onboarding/new", self.setup_values("alex") | {"existing_user_id": str(record["user_id"])})
        self.assertLess(response.status_code, 500)
        rows = self.query("SELECT * FROM employee_onboardings WHERE user_id=?", (record["user_id"],))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], record["id"])
        self.assertEqual(rows[0]["revision"], record["revision"])

    def test_invitation_is_copyable_hashed_expiring_and_sends_no_email(self):
        record, _ = self.enrol("new-hire", existing=False)
        url = f'/admin/onboarding/{record["id"]}/invite'
        issued_at = int(time.time())
        with patch("employee_onboarding.time.time", return_value=issued_at), \
             patch("smtplib.SMTP") as smtp, patch("smtplib.SMTP_SSL") as smtp_ssl:
            response = self.post(url, {"revision": str(record["revision"])})
            smtp.assert_not_called()
            smtp_ssl.assert_not_called()
        self.assertEqual(response.status_code, 200)
        tokens = re.findall(r"/activate/([A-Za-z0-9_-]+)", response.text)
        self.assertTrue(tokens, response.text[:2000])
        token = tokens[0]
        rows = self.query("SELECT * FROM invitations WHERE user_id=?", (record["user_id"],))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["token_hash"], hashlib.sha256(token.encode()).hexdigest())
        self.assertEqual(rows[0]["expires_at"], issued_at + 24 * 3600)
        expires_iso = datetime.fromtimestamp(rows[0]["expires_at"], timezone.utc).isoformat()
        self.assertIn(f'datetime="{expires_iso}"', response.text)
        self.assertIn("It expires in 24 hours and can be used once", response.text)
        self.assertIn("(Queensland time)", response.text)
        event = self.query("SELECT detail FROM onboarding_audit WHERE onboarding_id=? AND action='Setup link prepared'", (record["id"],))[0]
        self.assertIn(expires_iso, event["detail"])
        self.assertNotIn(token, json.dumps([dict(row) for row in rows]))
        again = self.post(url, {"revision": str(self.latest(record["id"])["revision"])})
        replacement = re.findall(r"/activate/([A-Za-z0-9_-]+)", again.text)[0]
        self.assertNotEqual(token, replacement)
        self.assertEqual(self.client.get("/activate/" + token).status_code, 400)
        self.assertEqual(len(self.query("SELECT * FROM invitations WHERE user_id=?", (record["user_id"],))), 1)
        self.post("/logout")
        activated = self.post("/activate/" + replacement, {"password": "synthetic-new-hire-password", "confirm_password": "synthetic-new-hire-password"})
        self.assertEqual(activated.status_code, 200)
        self.assertEqual(self.client.get("/activate/" + replacement).status_code, 400)
        self.assertEqual(self.login("new-hire", "synthetic-new-hire-password").request.path, "/employee/onboarding")

    def test_invitation_expires_at_exact_24_hour_boundary(self):
        record, _ = self.enrol("expiry-check", existing=False)
        response = self.post(f'/admin/onboarding/{record["id"]}/invite', {"revision": str(record["revision"])})
        token = re.findall(r"/activate/([A-Za-z0-9_-]+)", response.text)[0]
        expires_at = self.query("SELECT expires_at FROM invitations WHERE user_id=?", (record["user_id"],))[0][0]
        self.post("/logout")
        with patch("app.time.time", return_value=expires_at - 1):
            self.assertEqual(self.client.get("/activate/" + token).status_code, 200)
        with patch("app.time.time", return_value=expires_at):
            self.assertEqual(self.client.get("/activate/" + token).status_code, 400)
            response = self.post("/activate/" + token, {"password": "synthetic-new-hire-password", "confirm_password": "synthetic-new-hire-password"})
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.query("SELECT password_hash FROM users WHERE id=?", (record["user_id"],))[0][0])

    def test_personal_details_resume_and_payroll_is_not_plaintext(self):
        record, _ = self.enrol()
        self.sign_in_employee()
        response = self.save(record, self.details())
        self.assertLess(response.status_code, 400, response.text[:2000])
        row = self.latest(record["id"])
        self.assertIn("10 Example Street", row["profile_json"])
        self.assertNotIn("123456789", row["profile_json"])
        self.assertTrue(row["payroll_encrypted"])
        ciphertext = row["payroll_encrypted"]
        if isinstance(ciphertext, str):
            ciphertext = ciphertext.encode()
        self.assertNotIn(b"123456789", ciphertext)
        for event in self.query("SELECT detail FROM onboarding_audit WHERE onboarding_id=?", (record["id"],)):
            self.assertNotIn("123456789", event["detail"])
        self.post("/logout")
        self.assertEqual(self.login("alex", "test-staff-password").status_code, 200)
        page = self.client.get("/employee/onboarding?step=details")
        self.assertIn(b"10 Example Street", page.data)
        # A new application instance must restore the saved draft from the DB.
        second = create_app({"TESTING": True, "DATABASE": self.path, "SECRET_KEY": self.app.config["SECRET_KEY"],
                             "SESSION_COOKIE_SECURE": False, "APP_URL": "https://example.com"})
        client = second.test_client()
        with client.session_transaction() as session:
            session["uid"] = record["user_id"]
            session["version"] = self.query("SELECT auth_version FROM users WHERE id=?", (record["user_id"],))[0][0]
        page = client.get("/employee/onboarding?step=details")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"10 Example Street", page.data)

    def test_missing_csrf_cannot_change_employee_draft(self):
        record, _ = self.enrol()
        self.sign_in_employee()
        old = self.latest(record["id"])
        response = self.client.post("/employee/onboarding", data=self.details())
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.latest(record["id"])["profile_json"], old["profile_json"])
        self.assertEqual(self.latest(record["id"])["revision"], old["revision"])

    def test_current_handbook_signing_returns_pending_driver_to_onboarding(self):
        record, _ = self.enrol()
        self.install_handbook()
        self.sign_in_employee()
        response = self.client.get("/employee/onboarding/induction", follow_redirects=True)
        self.assertEqual(response.request.path, "/employee/induction")
        response = self.post("/employee/induction", {
            "version": induction.EDITION, "signature": "Alex Example", "consent": "yes",
            "ack": [item[0] for item in json.loads(induction.TERMS)["items"]],
        })
        self.assertEqual(response.request.path, "/employee/onboarding")
        self.assertEqual(len(self.query("SELECT * FROM handbook_signatures WHERE user_id=?", (record["user_id"],))), 1)
        self.assertEqual(self.client.get("/employee/dashboard").status_code, 302)

    def test_submission_cannot_skip_missing_induction_and_documents(self):
        record, _ = self.enrol()
        self.sign_in_employee()
        self.save(record, self.details())
        self.save(record, self.licences())
        response = self.post("/employee/onboarding", {
            "action": "submit", "revision": str(self.latest(record["id"])["revision"]),
            "final_signature": "Alex Example", "final_consent": "yes",
        })
        self.assertLess(response.status_code, 500)
        self.assertNotEqual(self.latest(record["id"])["status"], "submitted")
        self.assertFalse(self.query("SELECT * FROM onboarding_submissions WHERE onboarding_id=?", (record["id"],)))

    def prepare_complete_fixture(self):
        """Use actual endpoints for one full employee onboarding, in a temp DB."""
        record, _ = self.enrol()
        self.add("other-employee")
        self.install_handbook()
        response = self.post(f'/admin/onboarding/{record["id"]}/documents', {
            "action": "upload", "kind": "agreement", "title": "Fixture employment agreement",
            "version_label": "TEST-1", "issue_confirm": "yes", "revision": str(record["revision"]),
            "document": (io.BytesIO(self.pdf("Fixture final agreement")), "fixture-agreement.pdf"),
        })
        self.assertEqual(response.status_code, 200)
        documents = self.query("SELECT * FROM onboarding_documents WHERE onboarding_id=? AND active=1", (record["id"],))
        self.assertEqual(len(documents), 1)
        agreement = documents[0]
        self.sign_in_employee()
        self.assertEqual(self.save(record, self.details()).status_code, 200)
        self.assertEqual(self.save(record, self.licences()).status_code, 200)
        for category in ("licence_front", "licence_back"):
            response = self.post("/employee/onboarding/upload", {
                "category": category, "upload_key": secrets.token_urlsafe(24),
                "revision": str(self.latest(record["id"])["revision"]),
                "document": (io.BytesIO(self.pdf("Fixture " + category)), category + ".pdf"),
            })
            self.assertEqual(response.status_code, 200)
        self.client.get("/employee/onboarding/induction")
        self.post("/employee/induction", {
            "version": induction.EDITION, "signature": "Alex Example", "consent": "yes",
            "ack": [item[0] for item in json.loads(induction.TERMS)["items"]],
        })
        self.save(record, {"action": "save_video", "video_ack": "yes", "questions": "Fixture question"})
        response = self.post(f'/onboarding/documents/{agreement["id"]}/sign', {
            "digest": agreement["digest"], "version_label": agreement["version_label"],
            "signature": "Alex Example", "consent": "yes",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.query("SELECT * FROM onboarding_document_signatures WHERE document_id=?", (agreement["id"],))), 1)
        return record

    def test_complete_submission_requires_personal_consent_and_explicit_admin_release(self):
        record = self.prepare_complete_fixture()
        before = self.latest(record["id"])
        # A stale review must not sign a newer set of saved information.
        stale = self.save(record, {
            "action": "submit", "revision": str(before["revision"] - 1),
            "final_signature": "Alex Example", "final_consent": "yes",
        })
        self.assertEqual(stale.status_code, 409)
        self.assertFalse(self.query("SELECT * FROM onboarding_submissions"))
        for altered in ({"final_signature": "Another Person"}, {"final_consent": ""}):
            self.save(record, {"action": "submit", "final_signature": "Alex Example", "final_consent": "yes"} | altered)
            self.assertFalse(self.query("SELECT * FROM onboarding_submissions"))
        response = self.save(record, {"action": "submit", "final_signature": "Alex Example", "final_consent": "yes"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.latest(record["id"])["status"], "submitted")
        submissions = self.query("SELECT * FROM onboarding_submissions WHERE onboarding_id=?", (record["id"],))
        self.assertEqual(len(submissions), 1)
        snapshot = submissions[0]["snapshot_json"]
        self.assertNotIn("123456789", snapshot)
        self.assertIn("Fixture restriction", snapshot)
        self.assertIn("TEST-LF-001", snapshot)
        self.assertIn("TEST-1", snapshot)
        self.assertEqual(self.client.get("/employee/dashboard").status_code, 302)
        # Double-clicking submit, or trying to edit during review, cannot alter the signed snapshot.
        self.save(record, {"action": "submit", "final_signature": "Alex Example", "final_consent": "yes"})
        self.save(record, self.details(address="Changed while locked"))
        self.assertEqual(len(self.query("SELECT * FROM onboarding_submissions")), 1)
        self.assertEqual(self.query("SELECT snapshot_json FROM onboarding_submissions")[0][0], snapshot)
        self.assertNotIn("Changed while locked", self.latest(record["id"])["profile_json"])
        self.sign_in_admin()
        review = f'/admin/onboarding/{record["id"]}/review'
        self.post(review, {"action": "approve", "revision": str(self.latest(record["id"])["revision"]), "check": ["licences"]})
        self.assertEqual(self.latest(record["id"])["status"], "submitted")
        checks = ["licences", "work_rights", "site_induction", "practical_training", "policies", "payroll"]
        stale = self.post(review, {"action": "approve", "revision": "0", "check": checks})
        self.assertEqual(stale.status_code, 409)
        approved = self.post(review, {"action": "approve", "revision": str(self.latest(record["id"])["revision"]), "check": checks})
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(self.latest(record["id"])["status"], "approved")
        self.assertTrue(self.latest(record["id"])["approved_at"])
        self.assertEqual(self.sign_in_employee().request.path, "/employee/dashboard")

    def test_upload_and_submission_receipt_are_owner_or_admin_only(self):
        record = self.prepare_complete_fixture()
        self.save(record, {"action": "submit", "final_signature": "Alex Example", "final_consent": "yes"})
        upload = self.query("SELECT id FROM onboarding_uploads WHERE onboarding_id=? LIMIT 1", (record["id"],))[0][0]
        submission = self.query("SELECT id FROM onboarding_submissions WHERE onboarding_id=?", (record["id"],))[0][0]
        file_url = f"/employee/onboarding/files/{upload}"
        receipt_url = f"/onboarding/submissions/{submission}/receipt.pdf"
        self.assertEqual(self.client.get(file_url).status_code, 200)
        receipt = self.client.get(receipt_url)
        self.assertEqual(receipt.status_code, 200)
        self.assertTrue(receipt.data.startswith(b"%PDF"))
        self.sign_in_admin()
        self.assertEqual(self.client.get(file_url).status_code, 200)
        self.assertEqual(self.client.get(receipt_url).status_code, 200)
        self.sign_in_employee("other-employee")
        # Clear the unrelated employee's induction gate so ownership authorization itself is exercised.
        self.post("/employee/induction", {
            "version": induction.EDITION, "signature": "Alex Example", "consent": "yes",
            "ack": [item[0] for item in json.loads(induction.TERMS)["items"]],
        })
        for target in (file_url, receipt_url):
            result = self.client.get(target)
            self.assertEqual(result.status_code, 404)
            self.assertFalse(result.data.startswith(b"%PDF"))
        self.post("/logout")
        self.assertEqual(self.client.get(file_url).status_code, 302)
        self.assertEqual(self.client.get(receipt_url).status_code, 302)

    def test_request_changes_requires_reason_and_keeps_previous_signed_snapshot(self):
        record = self.prepare_complete_fixture()
        self.save(record, {"action": "submit", "final_signature": "Alex Example", "final_consent": "yes"})
        snapshot = self.query("SELECT snapshot_json FROM onboarding_submissions")[0][0]
        self.sign_in_admin()
        target = f'/admin/onboarding/{record["id"]}/review'
        self.post(target, {"action": "request_changes", "revision": str(self.latest(record["id"])["revision"]), "reason": " "})
        self.assertEqual(self.latest(record["id"])["status"], "submitted")
        self.post(target, {"action": "request_changes", "revision": str(self.latest(record["id"])["revision"]), "reason": "Confirm the residential address."})
        self.assertEqual(self.latest(record["id"])["status"], "changes_requested")
        self.assertEqual(self.latest(record["id"])["management_reason"], "Confirm the residential address.")
        self.sign_in_employee()
        self.save(record, self.details(address="20 Revised Example Street"))
        self.save(record, {"action": "submit", "final_signature": "Alex Example", "final_consent": "yes"})
        rows = self.query("SELECT snapshot_json FROM onboarding_submissions ORDER BY id")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], snapshot)
        self.assertIn("20 Revised Example Street", rows[1][0])
        self.assertEqual(len(self.query("SELECT * FROM handbook_signatures WHERE user_id=?", (record["user_id"],))), 1)
        self.assertEqual(len(self.query("SELECT * FROM onboarding_document_signatures WHERE user_id=?", (record["user_id"],))), 1)

    def test_upload_retry_is_idempotent_and_replacement_preserves_old_file(self):
        record, _ = self.enrol()
        self.sign_in_employee()
        key = secrets.token_urlsafe(24)
        raw = self.pdf("Original fixture licence front")
        data = {"category": "licence_front", "upload_key": key, "revision": str(record["revision"])}
        self.post("/employee/onboarding/upload", data | {"document": (io.BytesIO(raw), "front.pdf")})
        first = self.query("SELECT * FROM onboarding_uploads")[0]
        self.post("/employee/onboarding/upload", data | {"document": (io.BytesIO(raw), "front.pdf")})
        self.assertEqual(len(self.query("SELECT * FROM onboarding_uploads")), 1)
        replacement = self.pdf("Replacement fixture licence front")
        self.post("/employee/onboarding/upload", {
            "category": "licence_front", "upload_key": secrets.token_urlsafe(24),
            "revision": str(self.latest(record["id"])["revision"]),
            "document": (io.BytesIO(replacement), "replacement.pdf"),
        })
        rows = self.query("SELECT * FROM onboarding_uploads ORDER BY id")
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["active"] for r in rows], [0, 1])
        self.assertEqual(self.client.get(f'/employee/onboarding/files/{first["id"]}').data, raw)
        self.assertEqual(len(self.query("SELECT * FROM documents WHERE user_id=?", (record["user_id"],))), 2)
