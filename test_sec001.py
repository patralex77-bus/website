import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from werkzeug.datastructures import MultiDict
from app import create_app
from app.config import Config
from app.extensions import db
from app.models import AdminUser, BusRentalRequest, ContactRequest, AE1OrderSync, CustomerReview, SchoolDestination
from app.utils.spam import migrate
class TestConfig(Config):
    TESTING=True
    SECRET_KEY='sec001-test'
    SQLALCHEMY_DATABASE_URI='sqlite://'
    TURNSTILE_SITE_KEY=''
    TURNSTILE_SECRET_KEY=''
    SEC_RENDER_PROXY=False
class SpamTests(unittest.TestCase):
    def setUp(self):
        self.app=create_app(TestConfig)
        self.ctx=self.app.app_context()
        self.ctx.push()
        db.create_all()
        migrate()
        migrate()
        admin=AdminUser(username='test',password_hash='unused',is_active=True)
        db.session.add(admin)
        db.session.commit()
        self.c=self.app.test_client()
        self.admin_id=admin.id
        with self.c.session_transaction() as s:
            s['_csrf_token']='token'
            s['admin_id']=admin.id
    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
    def post(self,path,**data):
        return self.c.post(path,data={'_csrf_token':'token',**data})
    def contact(self,**args):
        data=dict(name='Élodie Łukasz',email='test@example.org',message='We need a coach for our group from Vienna.',privacy_consent='on')
        data.update(args)
        return self.post('/kontakt',**data)
    def bus(self,**args):
        data=dict(contact_name='Олександр',email='test@example.org',departure_place='Відень',destination='Kraków',customer_type='Firma',trip_type='Transfer',privacy_consent='on',date_start=(datetime.now()+timedelta(days=10)).date().isoformat(),passengers='50')
        data.update(args)
        return self.post('/anfrage',**data)
    @patch('app.routes.public.notify_contact_request')
    def test_contact_and_advertising(self,notify):
        self.assertEqual(self.contact().status_code,302)
        self.contact(email='another@example.org',subject='Calling your new leads',message='We offer an AI voice agent. Test it yourself. Opt out here: https://example.com')
        self.assertEqual([x.status for x in ContactRequest.query.order_by(ContactRequest.id)],['new','spam'])
        self.assertEqual(notify.call_count,1)
        self.assertEqual(self.c.get('/admin/contact-requests?status=spam').status_code,200)
        self.assertNotIn(b'Calling your new leads',self.c.get('/admin/contact-requests?status=all').data)
    @patch('app.routes.public.notify_bus_rental_request')
    def test_bus_validation(self,notify):
        self.assertEqual(self.bus().status_code,303)
        self.assertEqual(self.bus(date_start='1970-05-31').status_code,302)
        self.bus(passengers='-1')
        self.bus(website_url='robot')
        self.assertEqual(BusRentalRequest.query.count(),1)
        self.assertEqual(notify.call_count,1)
        self.assertEqual(self.c.get('/admin/bus-rental-requests').status_code,200)
    @patch('app.routes.public.notify_contact_request')
    def test_admin_lifecycle(self,notify):
        self.contact()
        i=ContactRequest.query.first()
        self.assertEqual(self.c.get(f'/admin/contact-requests/{i.id}').status_code,200)
        url='/admin/contact-requests/spam'
        self.post(url,ids=str(i.id),action='mark')
        self.assertEqual(i.status,'spam')
        self.post(url,ids=str(i.id),action='delete')
        self.assertIsNotNone(db.session.get(ContactRequest,i.id))
        self.post(url,ids=str(i.id),action='restore')
        self.assertEqual(i.status,'new')
        self.post(url,ids=str(i.id),action='mark')
        self.post(url,ids=str(i.id),action='delete',confirm_delete='yes')
        self.assertEqual(ContactRequest.query.count(),0)
    @patch('app.routes.public.notify_bus_rental_request')
    def test_bus_protected(self,notify):
        self.bus()
        i=BusRentalRequest.query.first()
        i.status='accepted'
        db.session.add(AE1OrderSync(request_id=i.id))
        db.session.commit()
        self.post('/admin/bus-rental-requests/spam',ids=str(i.id),action='mark')
        self.assertEqual(i.status,'accepted')
        self.assertEqual(self.c.get(f'/admin/bus-rental-requests/{i.id}').status_code,200)
    @patch('app.routes.public.notify_contact_request')
    def test_rate(self,notify):
        for _ in range(10): self.contact()
        self.assertEqual(ContactRequest.query.count(),8)
    @patch('app.routes.public.notify_contact_request')
    @patch('app.utils.spam.requests.post')
    def test_turnstile(self,verify,notify):
        self.app.config.update(TURNSTILE_SITE_KEY='test-site',TURNSTILE_SECRET_KEY='test-secret')
        self.contact()
        self.assertEqual(ContactRequest.query.count(),0)
        verify.return_value.json.return_value={'success':True,'hostname':'austria-express.eu','action':'public_form'}
        self.contact(**{'cf-turnstile-response':'test-token'})
        self.assertEqual(ContactRequest.query.count(),1)
    def test_validation_feedback(self):
        for path, data in [('/kontakt', {'name':'Test','email':'invalid','message':'A long test message','privacy_consent':'on','website_url':'robot'}),('/bewertungen',{'customer_name':'Test','email':'invalid','review_text':'A long test review message','privacy_consent':'on','website_url':'robot'})]:
            r=self.c.post(path,data={'_csrf_token':'token',**data},follow_redirects=True)
            self.assertIn('Sicherheitsprüfung fehlgeschlagen'.encode(),r.data)
        self.assertEqual(ContactRequest.query.count(),0)
        self.assertEqual(CustomerReview.query.count(),0)
    def test_public_templates(self):
        for url in ('/anfrage','/kontakt','/aktuelles'):
            r=self.c.get(url)
            self.assertEqual(r.status_code,200)
            self.assertIn(b'website_url',r.data)
    @patch('app.routes.public.notify_contact_request')
    def test_mark_csrf(self,notify):
        self.contact()
        i=ContactRequest.query.first()
        self.c.post('/admin/contact-requests/spam',data={'ids':i.id,'action':'mark'})
        self.assertEqual(i.status,'new')
    @patch('app.routes.public.notify_bus_rental_request')
    def test_school(self,notify):
        dest=SchoolDestination(title='Tiergarten Schönbrunn',slug='zoo',zone='A',category='Tiere',short_description='Zoo',distance_km=20,is_active=True)
        db.session.add(dest); db.session.commit()
        self.bus(request_kind='school',school_destination_slug='zoo',organisation='Schule Wien',date_end='1970-01-01')
        item=BusRentalRequest.query.one()
        self.assertEqual((item.destination,item.days,item.status),('Tiergarten Schönbrunn',1,'new'))
        self.bus(request_kind='school',school_destination_slug='zoo',organisation='Schule Wien',date_start='1970-01-01')
        self.assertEqual(BusRentalRequest.query.count(),1)
        self.assertEqual(notify.call_count,1)
    @patch('app.routes.public.notify_bus_rental_request')
    def test_bulk_and_marketing(self,notify):
        self.bus(email='a@example.org')
        self.bus(email='b@example.org')
        self.bus(email='c@example.org')
        ids=[i.id for i in BusRentalRequest.query.order_by(BusRentalRequest.id)]
        def bulk(action, selected, confirm=None):
            data=MultiDict([('_csrf_token','token'),('action',action)]+[('ids',str(i)) for i in selected])
            if confirm: data.add('confirm_delete','yes')
            return self.c.post('/admin/bus-rental-requests/spam',data=data)
        bulk('mark', ids[:2])
        self.assertEqual(BusRentalRequest.query.filter_by(status='spam').count(),2)
        result=self.c.get('/admin/marketing?period=all')
        self.assertEqual(result.status_code,200)
        self.assertEqual(self.c.get(f'/admin/bus-rental-requests/{ids[0]}').status_code,200)
        bulk('delete', ids,True)
        self.assertEqual(BusRentalRequest.query.count(),1)
        self.assertEqual(BusRentalRequest.query.one().id,ids[2])
    def test_review(self):
        data=dict(customer_name='International customer',email='review@example.org',review_text='A very professional coach company, thank you!',privacy_consent='on',rating='5')
        self.post('/bewertungen',**data)
        self.assertEqual(CustomerReview.query.one().status,'pending')
        self.post('/bewertungen',**{**data,'website_url':'spam'})
        self.assertEqual(CustomerReview.query.count(),1)
    @patch('app.routes.public.notify_contact_request')
    def test_legacy_migration(self,notify):
        from sqlalchemy import text, inspect
        self.contact()
        db.session.remove()
        with db.engine.begin() as conn:
            for table in ('bus_rental_requests','contact_requests'):
                for col in ('spam_previous_status','spam_score','spam_reason'):
                    conn.execute(text(f'ALTER TABLE {table} DROP COLUMN {col}'))
        migrate(); migrate()
        self.assertEqual(ContactRequest.query.one().email,'test@example.org')
        for table in ('bus_rental_requests','contact_requests'):
            self.assertTrue({'spam_previous_status','spam_score','spam_reason'}.issubset({c['name'] for c in inspect(db.engine).get_columns(table)}))
if __name__=='__main__': unittest.main()
