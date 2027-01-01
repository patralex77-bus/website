import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch, MagicMock

from app import create_app
from app.config import Config
from app.extensions import db
from app.models import AdminUser, BusRentalRequest, ContactRequest, InquiryConfirmation, InquiryConfirmationTemplate, SchoolDestination
from app.utils.spam import migrate
from app.utils.inquiry_confirmation import dispatch, reference_for, recipient_address, build_pdf
from app.utils.email_notifications import send_email


class TestConfig(Config):
    TESTING = True
    SECRET_KEY = "crm001-test"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    TURNSTILE_SITE_KEY = ""
    TURNSTILE_SECRET_KEY = ""
    SEC_RENDER_PROXY = False


class CRMTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        migrate()
        self.client = self.app.test_client()
        self.anon = self.app.test_client()
        admin = AdminUser(username="test-crm", password_hash="unused", is_active=True)
        db.session.add(admin)
        db.session.commit()
        self.admin_id = admin.id
        with self.client.session_transaction() as s:
            s["_csrf_token"] = "token"
            s["admin_id"] = self.admin_id
        self.mail = self.enterContext(patch("app.utils.inquiry_confirmation.send_email", return_value=(True, "sent")))
        self.office_bus = self.enterContext(patch("app.routes.public.notify_bus_rental_request"))
        self.office_contact = self.enterContext(patch("app.routes.public.notify_contact_request"))

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def post(self, url, **data):
        return self.client.post(url, data={"_csrf_token": "token", **data})

    def bus(self, **args):
        data = dict(contact_name="Олександр Müller", organisation="International Travel", email="bus@example.org",
                    departure_place="Wien", destination="Kraków", customer_type="Firma", trip_type="Transfer",
                    privacy_consent="on", date_start=(datetime.now(timezone.utc)+timedelta(days=10)).date().isoformat(),
                    passengers="50", bus_count="1", time_departure="08:00", time_return="17:00",
                    req_wifi="on", req_wc="on", route_description="Hotel pickup & <special> requests",
                    confirmation_language="en")
        data.update(args)
        response = self.post("/anfrage", **data)
        return response

    def contact(self, **args):
        data = dict(name="Elodie", email="contact@example.org", message="We would like to enquire about transport.",
                    privacy_consent="on", confirmation_language="de")
        data.update(args)
        return self.post("/kontakt", **data)

    def test_bus_confirmation_pdf_resend_and_download(self):
        response = self.bus()
        self.assertEqual(response.status_code, 303)
        item = BusRentalRequest.query.one()
        row = InquiryConfirmation.query.one()
        self.assertEqual(row.status, "sent")
        self.assertEqual(row.language, "en")
        self.assertTrue(row.sent_at)
        self.assertEqual(row.attempts, 1)
        self.assertTrue(row.pdf.startswith(b"%PDF-"))
        self.assertLess(len(row.pdf), 400000)
        original = row.pdf
        self.assertIn(row.reference, self.mail.call_args.args[0])
        self.assertIn("not a binding booking", self.mail.call_args.args[1])
        self.assertEqual(self.mail.call_args.kwargs["to_email"], "bus@example.org")
        self.assertEqual(self.mail.call_args.kwargs["attachment"][1], original)
        self.assertEqual(self.office_bus.call_count, 1)
        thanks = self.client.get(response.location)
        self.assertIn(row.reference.encode(), thanks.data)
        self.assertIn(b"confirmation email with your PDF", thanks.data)
        self.assertIn("no-store", thanks.headers["Cache-Control"])
        pdf_url = f"/admin/bus-rental-requests/{item.id}/confirmation.pdf"
        pdf_response = self.client.get(pdf_url)
        self.assertEqual(pdf_response.status_code, 200)
        self.assertEqual(pdf_response.data, original)
        self.assertIn("no-store", pdf_response.headers["Cache-Control"])
        self.assertIn("attachment", pdf_response.headers["Content-Disposition"])
        self.assertEqual(self.anon.get(pdf_url).status_code, 302)
        detail = self.client.get(f"/admin/bus-rental-requests/{item.id}")
        self.assertIn(b"Kundenbest", detail.data)
        self.assertIn(b"Gesendet", detail.data)
        self.assertFalse(dispatch(item)[0])
        self.assertEqual(self.mail.call_count, 1)
        resend = f"/admin/bus-rental-requests/{item.id}/confirmation/resend"
        self.post(resend)
        self.assertEqual(self.mail.call_count, 1)
        self.client.post(resend, data={"confirm_send":"yes"})
        self.assertEqual(self.mail.call_count, 1)
        self.post(resend, confirm_send="yes")
        self.assertEqual(self.mail.call_count, 2)
        self.assertEqual(InquiryConfirmation.query.one().attempts, 2)
        self.assertEqual(self.mail.call_args.kwargs["attachment"][1], original)

    def test_school_and_contact(self):
        destination = SchoolDestination(title="Tiergarten Schönbrunn",slug="zoo",zone="A",category="Tiere",short_description="Zoo",distance_km=20,is_active=True)
        db.session.add(destination)
        db.session.commit()
        self.bus(request_kind="school", school_destination_slug="zoo", confirmation_language="de")
        school = BusRentalRequest.query.one()
        first = InquiryConfirmation.query.filter_by(bus_id=school.id).one()
        self.assertEqual(school.trip_type, "Schulfahrt")
        self.assertEqual(school.destination, destination.title)
        self.assertIn("Bestätigung Ihrer Busanfrage", self.mail.call_args.args[0])
        self.assertTrue(first.pdf.startswith(b"%PDF-"))
        self.contact(confirmation_language="en")
        contact = ContactRequest.query.one()
        second = InquiryConfirmation.query.filter_by(contact_id=contact.id).one()
        self.assertEqual(second.status, "sent")
        self.assertNotEqual(first.reference, second.reference)
        self.assertTrue(second.reference.startswith("AE-K-"))
        self.assertIsNone(self.mail.call_args.kwargs["attachment"])
        self.assertEqual(self.mail.call_args.kwargs["to_email"], contact.email)
        self.assertEqual(self.office_contact.call_count, 1)
        self.assertIn(second.reference.encode(), self.client.get("/kontakt").data)

    def test_spam_and_deletion(self):
        self.contact(subject="New leads", message="We offer AI voice agent and lead generation. Opt out here. Free trial.")
        spam = ContactRequest.query.one()
        self.assertEqual(spam.status, "spam")
        self.assertEqual(InquiryConfirmation.query.count(), 0)
        self.assertEqual(self.mail.call_count, 0)
        self.assertEqual(self.office_contact.call_count, 0)
        self.post(f"/admin/contact-requests/{spam.id}/confirmation/resend", confirm_send="yes")
        self.assertEqual(self.mail.call_count, 0)
        self.bus(email="other@example.org")
        item = BusRentalRequest.query.one()
        self.post("/admin/bus-rental-requests/spam", ids=str(item.id), action="mark")
        self.assertEqual(self.client.get(f"/admin/bus-rental-requests/{item.id}/confirmation.pdf").status_code,404)
        self.post(f"/admin/bus-rental-requests/{item.id}/confirmation/resend", confirm_send="yes")
        self.assertEqual(self.mail.call_count, 1)
        self.post("/admin/bus-rental-requests/spam", ids=str(item.id), action="delete", confirm_delete="yes")
        self.assertEqual(InquiryConfirmation.query.count(), 0)
        self.assertEqual(BusRentalRequest.query.count(), 0)

    def test_failure_retains_request_and_can_retry(self):
        self.mail.return_value = (False, "secret SMTP details")
        response = self.bus()
        item = BusRentalRequest.query.one()
        row = InquiryConfirmation.query.one()
        self.assertEqual(row.status, "failed")
        self.assertNotIn("secret", row.last_error)
        self.assertIsNone(row.sent_at)
        self.assertTrue(row.pdf.startswith(b"%PDF-"))
        self.assertIn(b"could not be sent", self.client.get(response.location).data)
        self.mail.return_value = (True, "sent")
        self.post(f"/admin/bus-rental-requests/{item.id}/confirmation/resend", confirm_send="yes")
        self.assertEqual(row.status, "sent")
        self.assertEqual(row.attempts, 2)
        self.assertEqual(BusRentalRequest.query.count(), 1)

    def test_old_record_no_automatic_send_and_template_edit(self):
        old = BusRentalRequest(customer_type="Firma", contact_name="Old", email="old@example.org",
                               trip_type="Transfer", departure_place="Vienna", destination="Paris",
                               created_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
        db.session.add(old)
        db.session.commit()
        self.assertIn("2026", reference_for(old))
        self.assertEqual(self.client.get(f"/admin/bus-rental-requests/{old.id}/confirmation.pdf").status_code,200)
        self.assertEqual(InquiryConfirmation.query.count(),0)
        self.assertEqual(self.mail.call_count,0)
        self.assertEqual(self.client.get("/admin/email-settings").status_code,200)
        self.post("/admin/email-settings/confirmation-templates",template_key="bus-en",subject="Custom acknowledgement",body="Custom body")
        self.assertEqual(InquiryConfirmationTemplate.query.count(),1)
        self.post("/admin/email-settings/confirmation-templates",template_key="bus-en",subject="Bad\nBcc: other@example.org",body="Bad")
        self.assertEqual(InquiryConfirmationTemplate.query.one().subject,"Custom acknowledgement")
        self.post(f"/admin/bus-rental-requests/{old.id}/confirmation/resend",confirm_send="yes",confirmation_language="en")
        self.assertEqual(InquiryConfirmation.query.one().language,"en")
        self.assertIn("Custom acknowledgement", self.mail.call_args.args[0])
        self.assertIn("Custom body",self.mail.call_args.args[1])
        self.assertIn("not a binding booking", self.mail.call_args.args[1])

    def test_long_multilingual_program_and_malicious_markup(self):
        self.bus(route_description=("Олександр – Łódź – Wien & <img src='http://invalid.local/x'>\n" * 150))
        row = InquiryConfirmation.query.one()
        self.assertEqual(row.status,"sent")
        self.assertTrue(row.pdf.startswith(b"%PDF-"))
        # Keep a sample only in a local test directory for manual rendering if requested.
        if os.getenv("CRM_PDF_TEST_OUTPUT"):
            from pathlib import Path
            Path(os.environ["CRM_PDF_TEST_OUTPUT"]).write_bytes(row.pdf)

    def test_sending_lock(self):
        self.bus()
        row = InquiryConfirmation.query.one()
        row.status = "sending"
        row.attempted_at = datetime.now(timezone.utc)
        db.session.commit()
        item = BusRentalRequest.query.one()
        self.assertFalse(dispatch(item, manual=True)[0])
        self.assertEqual(self.mail.call_count,1)

    def test_office_only_synthetic_preview(self):
        with patch("app.routes.admin.send_email", return_value=(True,"sent")) as send:
            self.post("/admin/email-settings/confirmation-test",template_key="bus-de")
            self.assertEqual(send.call_count,0)
            self.post("/admin/email-settings/confirmation-test",template_key="bus-de",confirm_send="yes")
            self.assertEqual(send.call_count,1)
            self.assertTrue(send.call_args.kwargs["attachment"][1].startswith(b"%PDF-"))
            self.assertNotIn("to_email",send.call_args.kwargs)
            self.assertTrue(send.call_args.args[0].startswith("[TEST"))
            self.assertEqual(BusRentalRequest.query.count(),0)
            self.assertEqual(InquiryConfirmation.query.count(),0)

    def test_recipient_validator(self):
        self.assertEqual(recipient_address("alex+travel@example.org"),"alex+travel@example.org")
        for value in ("victim@example.org,other@example.org", "foo@example.org\nBcc: bar@example.org", "John <foo@example.org>"):
            with self.assertRaises((ValueError,TypeError)):
                recipient_address(value)

    def test_real_mime_assembly_with_mock_smtp(self):
        env = dict(EMAIL_NOTIFICATIONS_ENABLED="true",SMTP_HOST="smtp.example.org",SMTP_PORT="587",
                   SMTP_USE_TLS="true",SMTP_USE_SSL="false",SMTP_USERNAME="",SMTP_PASSWORD="",MAIL_FROM="office@example.org",NOTIFICATION_TO="office@example.org")
        with patch.dict(os.environ,env,clear=False), patch("app.utils.email_notifications.smtplib.SMTP") as smtp:
            self.assertTrue(send_email("Test", "Confirmation",to_email="customer@example.org",attachment=("Test.pdf",b"%PDF-1.4"))[0])
            msg = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
            self.assertEqual(msg["To"],"customer@example.org")
            attachments = list(msg.iter_attachments())
            self.assertEqual(len(attachments),1)
            self.assertEqual(attachments[0].get_content_type(),"application/pdf")
            self.assertEqual(attachments[0].get_payload(decode=True),b"%PDF-1.4")


if __name__ == "__main__":
    unittest.main()
