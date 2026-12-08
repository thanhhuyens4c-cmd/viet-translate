"""Thông báo tài chính cho admin khi khách / PDV hủy hợp đồng, giải ngân, voucher, vi phạm (theo điều khoản)."""
import os
import time
import unittest
from datetime import datetime, timedelta

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ.pop('PAYMENT_MODE', None)

from app import app, db
from models import User, Job, Contract, AdminNotification, TranslatorProfile
from services import payments, lifecycle, finance_alerts

NOW = datetime(2026, 12, 1, 3, 0)


class FinanceAlertTests(unittest.TestCase):
    def setUp(self):
        app.config['TESTING'] = True
        self.ctx = app.app_context()
        self.ctx.push()
        self.client = app.test_client()
        u = str(time.time()).replace('.', '')
        self.hirer = User(name='Khách A', email=f'ah{u}@t.com', password_hash='x', role='hirer')
        self.trans = User(name='PDV B', email=f'at{u}@t.com', password_hash='x', role='translator')
        self.admin = User(name='Admin', email=f'aa{u}@t.com', password_hash='x', role='admin',
                          admin_role='super_admin', is_admin=True)
        db.session.add_all([self.hirer, self.trans, self.admin])
        db.session.flush()
        db.session.add(TranslatorProfile(user_id=self.trans.id, languages='Tiếng Anh'))
        db.session.commit()
        AdminNotification.query.delete()

    def tearDown(self):
        db.session.rollback()
        db.session.remove()
        self.ctx.pop()

    def contract(self, date=None, group='translation', unit='page', quantity=12, price=2_160_000):
        job = Job(hirer_id=self.hirer.id, title='J', description='d', status='open',
                  category_group=group, pricing_unit=unit, quantity=quantity)
        db.session.add(job)
        db.session.flush()
        c = Contract(job_id=job.id, hirer_id=self.hirer.id, translator_id=self.trans.id, agreed_price=price,
                     status='in_progress', scheduled_date=date,
                     scheduled_time_start='09:00' if date else None, scheduled_time_end='17:00' if date else None)
        db.session.add(c)
        db.session.flush()
        payments.record_deposit(c, self.hirer.id)
        lifecycle.mark_paid(c, now=NOW)
        db.session.flush()
        return c

    def notifs(self, type_):
        return AdminNotification.query.filter_by(type=type_).all()

    def test_hirer_cancel_before_start_notifies_full_refund_to_wallet(self):
        c = self.contract()
        lifecycle.cancel_by_hirer(c, self.hirer.id, now=NOW + timedelta(hours=1))
        [n] = self.notifs('FIN_REFUND_HIRER')
        summary, rows = finance_alerts.parse(n)
        rows = dict(rows)
        self.assertEqual(rows['Tổng hoàn cho khách'], '2.203.200đ')
        self.assertEqual(rows['Tỷ lệ hoàn giá hợp đồng'], '100%')
        self.assertIn('Mục 5', rows['Điều khoản áp dụng'])
        self.assertIn('ví', summary)

    def test_event_cancel_50_percent_shows_split(self):
        c = self.contract(date='2026-12-05', group='interpretation_other', unit='hour', quantity=4, price=1_000_000)
        lifecycle.cancel_by_hirer(c, self.hirer.id, now=datetime(2026, 12, 2, 0, 0))  # còn ~3 ngày
        rows = dict(finance_alerts.parse(self.notifs('FIN_REFUND_HIRER')[0])[1])
        self.assertEqual(rows['Tỷ lệ hoàn giá hợp đồng'], '50%')
        self.assertEqual(rows['PDV nhận, trước hoa hồng'], '500.000đ')

    def test_translator_no_show_notifies_refund_voucher_violation(self):
        c = self.contract()
        lifecycle.cancel_by_translator(c, now=NOW, no_show=True, refund_to='original')
        rows = dict(finance_alerts.parse(self.notifs('FIN_REFUND_TRANSLATOR')[0])[1])
        self.assertEqual(rows['Hoa hồng sàn'], 'Miễn hoa hồng')
        self.assertIn('Phương thức gốc', rows['Nơi nhận tiền hoàn'])
        self.assertEqual(len(self.notifs('FIN_VOUCHER')), 1)
        self.assertEqual(len(self.notifs('FIN_VIOLATION')), 1)

    def test_three_points_locks_account_and_notifies(self):
        lifecycle.cancel_by_translator(self.contract(), now=NOW, no_show=True)
        lifecycle.cancel_by_translator(self.contract(), now=NOW, no_show=False)
        self.assertEqual(len(self.notifs('FIN_ACCOUNT_LOCKED')), 1)

    def test_release_notifies(self):
        c = self.contract()
        lifecycle.complete_contract(c)
        self.assertEqual(len(self.notifs('FIN_RELEASE')), 1)

    def login_admin(self):
        now_ts = datetime.utcnow().timestamp()
        with self.client.session_transaction() as s:
            s.update(admin_id=self.admin.id, admin_role='super_admin', admin_session_created=now_ts,
                     admin_session_last_seen=now_ts, admin_csrf_token='tok')

    def test_refund_to_original_shows_customer_bank_account(self):
        import uuid
        from models import PayoutMethod, PaymentTransaction
        db.session.add(PayoutMethod(id=str(uuid.uuid4()), user_id=self.hirer.id, bank_code='VCB',
                                    bank_short_name='Vietcombank', bank_name='Ngoại thương',
                                    account_number='0123456789', masked_account_number='****6789',
                                    account_holder_name='NGUYEN VAN A', is_default=True))
        c = self.contract()
        lifecycle.cancel_by_translator(c, now=NOW, refund_to='original')
        db.session.commit()
        refund = PaymentTransaction.query.filter_by(contract_id=c.id, kind='refund').one()
        self.assertEqual(refund.payout_info['account_number'], '0123456789')
        rows = dict(finance_alerts.parse(self.notifs('FIN_REFUND_TRANSLATOR')[0])[1])
        self.assertIn('0123456789', rows['Tài khoản nhận hoàn'])
        self.login_admin()
        html = self.client.get('/admin/notifications?cat=action').get_data(as_text=True)
        self.assertIn('0123456789', html)
        self.assertIn('NGUYEN VAN A', html)
        self.assertIn(f'HOAN TIEN HD{c.id}', html)
        # Đánh dấu đã chuyển khoản: thông báo hết "Cần xử lý".
        r = self.client.post(f'/admin/payments/{refund.id}/complete-withdrawal',
                             data={'_csrf_token': 'tok', 'next': '/admin/notifications?cat=action'})
        self.assertEqual(r.status_code, 302)
        html = self.client.get('/admin/notifications?cat=action').get_data(as_text=True)
        self.assertNotIn('0123456789', html)

    def test_refund_without_account_warns_admin(self):
        c = self.contract()
        lifecycle.cancel_by_translator(c, now=NOW, refund_to='original')
        db.session.commit()
        self.login_admin()
        html = self.client.get('/admin/notifications?cat=action').get_data(as_text=True)
        self.assertIn('chưa khai báo tài khoản', html)

    def test_admin_page_shows_finance_breakdown_and_action_filter(self):
        c = self.contract()
        lifecycle.cancel_by_translator(c, now=NOW, refund_to='original')
        db.session.commit()
        now_ts = datetime.utcnow().timestamp()
        with self.client.session_transaction() as s:
            s['admin_id'] = self.admin.id
            s['admin_role'] = 'super_admin'
            s['admin_session_created'] = now_ts
            s['admin_session_last_seen'] = now_ts
            s['admin_csrf_token'] = 'tok'
        for cat in ('all', 'finance', 'refund', 'action'):
            r = self.client.get(f'/admin/notifications?cat={cat}')
            self.assertEqual(r.status_code, 200, cat)
            html = r.get_data(as_text=True)
            self.assertIn('Bảng kê tài chính', html, cat)
            self.assertIn('Hoàn tiền chờ chuyển khoản', html)
        self.assertIn('Cần xử lý', html)


if __name__ == '__main__':
    unittest.main()
