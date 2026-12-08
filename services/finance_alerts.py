"""Thông báo tài chính cho trang quản trị, bám theo Điều khoản phí và hoàn tiền.

Mỗi lần tiền của một hợp đồng đổi chỗ (khách hủy, phiên dịch viên hủy hoặc vắng mặt, hoàn vì trễ hạn,
kết luận khiếu nại, giải ngân, voucher bồi thường, vi phạm, khóa tài khoản) sàn ghi một AdminNotification
loại FIN_*. Phần chi tiết lưu trong `message`: dòng đầu là tóm tắt, các dòng sau dạng "Nhãn|Giá trị"
để trang admin hiện thành bảng kê.

Các hàm ở đây không commit: chạy chung giao dịch với thao tác tiền gọi chúng.
"""
from flask import has_request_context, url_for

from models import db, AdminNotification

# Loại thông báo tài chính và cách hiển thị (nhãn, nhóm màu).
TYPES = {
    'FIN_REFUND_HIRER':      ('Khách hủy, hoàn tiền', 'refund'),
    'FIN_REFUND_TRANSLATOR': ('PDV hủy / vắng mặt, hoàn tiền', 'refund'),
    'FIN_REFUND_LATE':       ('Hoàn vì PDV trễ hạn', 'refund'),
    'FIN_REFUND_ADMIN':      ('Sàn hoàn tiền / kết luận khiếu nại', 'refund'),
    'FIN_CANCEL_UNPAID':     ('Hủy trước khi thanh toán', 'info'),
    'FIN_RELEASE':           ('Giải ngân cho PDV', 'release'),
    'FIN_VOUCHER':           ('Voucher bồi thường', 'voucher'),
    'FIN_VIOLATION':         ('Ghi vi phạm PDV', 'violation'),
    'FIN_ACCOUNT_LOCKED':    ('Khóa tài khoản PDV', 'danger'),
    'WALLET_WITHDRAW':       ('Yêu cầu rút tiền', 'payout'),
    'PAYMENT_ISSUE':         ('Sự cố thanh toán', 'danger'),
}
FINANCE_TYPES = tuple(TYPES)
REFUND_TYPES = tuple(t for t, (_, g) in TYPES.items() if g == 'refund')

POLICY_LABELS = {
    'document': 'Dịch tài liệu',
    'event': 'Phiên dịch dưới 1 ngày',
    'conference': 'Hội nghị nhiều ngày / cabin',
}
# Điều khoản áp dụng cho từng tình huống, để admin đối chiếu nhanh.
TERMS_HIRER = {'document': 'Mục 5 – Hoàn tiền dịch tài liệu',
               'event': 'Mục 6 – bảng thứ nhất (phiên dịch dưới 1 ngày)',
               'conference': 'Mục 6 – bảng thứ hai (hội nghị, cabin)'}
CANCELLER_LABELS = {'hirer': 'Khách hàng', 'translator': 'Phiên dịch viên',
                    'admin': 'Nhân viên sàn', 'system': 'Hệ thống'}


def vnd(amount):
    return f"{int(amount or 0):,}".replace(',', '.') + 'đ'


def _url(endpoint, **kw):
    if not has_request_context():
        return None
    try:
        return url_for(endpoint, **kw)
    except Exception:
        return None


def _push(type_, title, summary, rows, related_id=None, url=None):
    lines = [summary] + [f"{k}|{v}" for k, v in rows if v not in (None, '')]
    db.session.add(AdminNotification(type=type_, title=title[:255], message='\n'.join(lines),
                                     url=url, related_id=related_id))


def parse(notif):
    """Tách message thành (tóm tắt, [(nhãn, giá trị)]) để template hiển thị."""
    parts = (notif.message or '').split('\n')
    rows = []
    for line in parts[1:]:
        if '|' in line:
            k, v = line.split('|', 1)
            rows.append((k, v))
    return parts[0], rows


def _who(user):
    if user is None:
        return '—'
    name = getattr(user, 'name', None) or getattr(user, 'email', '')
    return f"{name} (#{user.id})"


def _account_text(user_id, user):
    from services.payout_methods import get_default_payout_method
    acc = get_default_payout_method(user_id) or {}
    if acc.get('account_number'):
        return (f"{acc.get('bank_short_name') or acc.get('bank_code') or ''} · STK {acc['account_number']}"
                f" · Chủ TK {acc.get('account_holder_name') or ''}")
    contact = ' · '.join(x for x in (getattr(user, 'email', ''), getattr(user, 'phone', '')) if x)
    return f"Khách chưa khai báo tài khoản – liên hệ {contact}" if contact else 'Khách chưa khai báo tài khoản'


def _contract_rows(c):
    return [
        ('Hợp đồng', f"#{c.id}"),
        ('Loại dịch vụ', POLICY_LABELS.get(c.refund_policy, c.refund_policy or '—')),
        ('Khách hàng', _who(c.hirer)),
        ('Phiên dịch viên', _who(c.translator)),
        ('Giá hợp đồng', vnd(c.agreed_price)),
        ('Phí dịch vụ 2% khách đã trả', vnd(c.client_fee)),
    ]


# ─── Hủy / hoàn tiền ──────────────────────────────────────────────────────────

def settlement(contract, result, *, refund_percent, refund_fee, refund_to, waive_commission,
               cancelled_by, reason, final_status):
    """Gọi từ lifecycle.settle sau khi đã chia tiền."""
    c = contract
    reason = reason or ''
    if cancelled_by == 'translator':
        type_ = 'FIN_REFUND_TRANSLATOR'
        term = 'Mục 7 – Phiên dịch viên hủy hoặc vắng mặt'
    elif cancelled_by == 'hirer' and 'trễ hạn' in reason:
        type_ = 'FIN_REFUND_LATE'
        term = 'Mục 5 – PDV trễ hạn quá 24 giờ, khách hủy (hoàn 100% về phương thức gốc)'
    elif cancelled_by == 'hirer':
        type_ = 'FIN_REFUND_HIRER'
        term = TERMS_HIRER.get(c.refund_policy, 'Mục 5 / 6')
    else:
        type_ = 'FIN_REFUND_ADMIN'
        term = 'Mục 8 – Tranh chấp' if 'Khiếu nại' in reason else 'Quyết định của sàn'

    refund = result['refund']
    pending_transfer = refund > 0 and refund_to == 'original'
    fee_back = (c.client_fee or 0) if refund_fee else 0
    translator_gross = result['translator_net'] + result['commission']

    who = CANCELLER_LABELS.get(cancelled_by, cancelled_by or 'Sàn')
    title = f"HĐ #{c.id}: {who} hủy – hoàn khách {vnd(refund)}" if final_status == 'cancelled' \
        else f"HĐ #{c.id}: kết luận khiếu nại – hoàn khách {vnd(refund)}"
    if pending_transfer:
        summary = (f"Cần chuyển khoản hoàn {vnd(refund)} về phương thức thanh toán gốc của khách trong 5–7 ngày "
                   f"làm việc, rồi đánh dấu đã chuyển ở trang Tài chính.")
    elif refund > 0:
        summary = f"Đã hoàn {vnd(refund)} vào ví VietTranslate của khách ngay lập tức. Không cần thao tác."
    else:
        summary = "Khách không được hoàn tiền theo điều khoản. Toàn bộ giá hợp đồng chuyển cho phiên dịch viên."

    rows = _contract_rows(c) + [
        ('Bên hủy', who),
        ('Lý do', reason),
        ('Điều khoản áp dụng', term),
        ('Tỷ lệ hoàn giá hợp đồng', f"{refund_percent}%"),
        ('Hoàn phần giá hợp đồng', vnd(refund - fee_back)),
        ('Hoàn phí dịch vụ 2%', vnd(fee_back) if refund_fee else 'Không hoàn'),
        ('Tổng hoàn cho khách', vnd(refund)),
        ('Nơi nhận tiền hoàn', 'Phương thức gốc – chờ admin chuyển khoản (5–7 ngày làm việc)' if pending_transfer
         else ('Ví VietTranslate (ngay)' if refund > 0 else '—')),
        ('PDV nhận, trước hoa hồng', vnd(translator_gross)),
        ('Hoa hồng sàn', 'Miễn hoa hồng' if waive_commission else vnd(result['commission'])),
        ('PDV thực nhận vào ví', vnd(result['translator_net'])),
        ('Sàn thu', vnd(result['platform_fee'])),
        ('Tài khoản nhận hoàn', _account_text(c.hirer_id, c.hirer) if pending_transfer else None),
        ('Phí chuyển khoản hoàn tiền', ('Sàn chịu (lỗi PDV hoặc sàn)' if cancelled_by in ('translator', 'admin')
                                        or type_ == 'FIN_REFUND_LATE' else 'Theo bên có lỗi')
         if pending_transfer else None),
    ]
    _push(type_, title, summary, rows, related_id=c.id,
          url=_url('admin_finance', tab='payouts') if pending_transfer else _url('admin_contracts'))


def cancel_unpaid(contract, by):
    who = CANCELLER_LABELS.get(by, by)
    _push('FIN_CANCEL_UNPAID', f"HĐ #{contract.id}: {who} hủy trước khi thanh toán",
          'Sàn chưa giữ tiền nên không có khoản hoàn. Lịch của phiên dịch viên đã được nhả.',
          _contract_rows(contract) + [('Bên hủy', who), ('Lý do', contract.cancel_reason)],
          related_id=contract.id, url=_url('admin_contracts'))


def release(contract):
    c = contract
    _push('FIN_RELEASE', f"HĐ #{c.id}: giải ngân {vnd(c.translator_net)} cho PDV",
          'Khách nghiệm thu hoặc hết hạn tự giải ngân (mục 4). Hoa hồng đã trừ, phần còn lại vào ví PDV.',
          _contract_rows(c) + [
              ('Hoa hồng trừ vào PDV', vnd(c.commission)),
              ('PDV thực nhận vào ví', vnd(c.translator_net)),
              ('Sàn thu (2% + hoa hồng)', vnd((c.client_fee or 0) + (c.commission or 0))),
          ], related_id=c.id, url=_url('admin_finance', tab='contracts'))


def voucher(contract, amount):
    _push('FIN_VOUCHER', f"HĐ #{contract.id}: voucher bồi thường {vnd(amount)} cho khách",
          'PDV không đến hoặc không nộp bài, không báo trước (mục 7). Voucher không rút được về ngân hàng.',
          _contract_rows(contract) + [('Voucher (10% giá hợp đồng)', vnd(amount))],
          related_id=contract.id, url=_url('admin_contracts'))


def violation(contract, points, reason, total_points):
    _push('FIN_VIOLATION', f"PDV #{contract.translator_id}: +{points} vi phạm (HĐ #{contract.id})",
          f"Tổng {total_points}/3 điểm vi phạm trong 12 tháng. Đủ 3 điểm thì tài khoản bị khóa để sàn xem xét.",
          [('Phiên dịch viên', _who(contract.translator)), ('Hợp đồng', f"#{contract.id}"),
           ('Lý do', reason), ('Điểm lần này', str(points)), ('Tổng 12 tháng', f"{total_points}/3")],
          related_id=contract.translator_id, url=_url('admin_translators'))


def account_locked(contract, total_points):
    _push('FIN_ACCOUNT_LOCKED', f"Khóa tài khoản PDV #{contract.translator_id}: đủ {total_points} vi phạm",
          'Tài khoản đã bị khóa tự động theo mục 7. Cần nhân viên sàn xem xét và quyết định mở lại.',
          [('Phiên dịch viên', _who(contract.translator)), ('Hợp đồng gây khóa', f"#{contract.id}"),
           ('Tổng vi phạm 12 tháng', f"{total_points}/3")],
          related_id=contract.translator_id, url=_url('admin_users'))
