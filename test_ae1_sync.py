"""Website bridge tests against disposable SQLite and a stub transport."""
import os
import unittest
from decimal import Decimal
from unittest.mock import patch, Mock

from flask import Flask
from app.extensions import db
from app.models import BusRentalRequest, MarketingOrderValue, AE1OrderSync
from app.ae1_sync import mark_changed, sync_one


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.env = patch.dict(os.environ, {"AE1_WEBSITE_BRIDGE_TOKEN": "test-token-only-" + "x"*32})
        self.env.start()
        self.item = BusRentalRequest(customer_type="School", contact_name="Synthetic",
            email="synthetic@example.invalid", trip_type="School", departure_place="Wien",
            destination="Wachau", status="accepted", date_start="2044-06-01", passengers=45)
        db.session.add(self.item)
        db.session.flush()
        self.rid = self.item.id
        db.session.add(MarketingOrderValue(request_id=self.rid,gross=Decimal("850"),reference="TEST-1"))
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.env.stop()
        self.ctx.pop()

    @patch("app.ae1_sync.requests.post")
    def test_explicit_queue_and_retries(self, post):
        self.assertEqual(sync_one(self.rid), "not_queued")
        post.assert_not_called()
        mark_changed(self.rid, create=True)
        db.session.commit()
        post.side_effect = __import__("requests").ConnectionError()
        self.assertEqual(sync_one(self.rid), "error")
        self.assertEqual(db.session.get(AE1OrderSync,self.rid).attempts, 1)
        post.side_effect = None
        post.return_value = Mock(status_code=200)
        post.return_value.json.return_value = dict(ok=True, state="linked", order_id=44, planned_direct_eur=100)
        self.assertEqual(sync_one(self.rid), "linked")
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["gross_eur"], "850.00")
        self.assertEqual(sent["price_basis"], "gross")
        self.assertNotIn("attribution", sent)
        self.assertEqual(db.session.get(AE1OrderSync,self.rid).remote_order_id, 44)
        self.item.status = "declined"
        mark_changed(self.rid)
        db.session.commit()
        post.return_value.json.return_value = dict(ok=True, state="review", order_id=44)
        self.assertEqual(sync_one(self.rid), "review")
        self.assertEqual(post.call_args.kwargs["json"], {"state":"inactive"})


if __name__ == "__main__":
    unittest.main()
