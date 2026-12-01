"""已结算交接的标记与后续改动核查。

场景基础数据（tests/helpers.py）：J2026-001、J2026-002 共用发方皮重磅单
S-T-COM，各有 +200 kg 差额。先确认更正 S-T-COM 15000→15200，两笔交接
两端净重均为 36800，再按需标记结算。
"""

import sqlite3
import threading
import time

from app import create_app
from app.db import get_db, load_settlements, load_tickets
from tests.helpers import import_sample, upload_csv

CONFLICT_FLASH = '本次导入已整批退回'

TICKETS_HEADER = 'ticket_no,weight_kg\n'
HANDOVER_HEADER = ('handover_no,sender_gross_ticket,sender_tare_ticket,'
                   'receiver_gross_ticket,receiver_tare_ticket\n')


def balance_and_settle(client, handovers=('J2026-001', 'J2026-002')):
    """导入样例数据、确认 S-T-COM 更正（两笔各差 200）后标记结算。"""
    import_sample(client)
    client.post('/confirm',
                data={'ticket_no': 'S-T-COM', 'new_weight': '15200'},
                follow_redirects=True)
    for no in handovers:
        client.post(f'/handovers/{no}/settle', follow_redirects=True)


def ticket_weight(app, ticket_no):
    with app.app_context():
        return load_tickets(get_db()).get(ticket_no)


def settled(app):
    with app.app_context():
        return load_settlements(get_db())


def handover_refs(app):
    with app.app_context():
        rows = get_db().execute(
            'SELECT handover_no, sender_gross_ticket, sender_tare_ticket,'
            ' receiver_gross_ticket, receiver_tare_ticket'
            ' FROM handovers ORDER BY handover_no').fetchall()
    return {r['handover_no']: dict(r) for r in rows}


def test_settle_requires_balanced_non_negative(client, app):
    import_sample(client)
    # 两笔交接各有 200 差额，不能结算
    resp = client.post('/handovers/J2026-001/settle', follow_redirects=True)
    assert '两端净重不相等' in resp.get_data(as_text=True)
    assert settled(app) == {}

    balance_and_settle(client, handovers=('J2026-001',))
    s = settled(app)['J2026-001']
    assert (s['sender_net'], s['receiver_net']) == (36800, 36800)

    # 重复标记：幂等提示，不重复写入
    resp = client.post('/handovers/J2026-001/settle', follow_redirects=True)
    assert '已结算，无需重复标记' in resp.get_data(as_text=True)

    page = client.get('/handovers').get_data(as_text=True)
    assert '已结算' in page
    assert '结算时发方 36800 / 收方 36800 kg' in page
    assert '已结算交接不能删除' in page


def test_settle_refuses_negative_net(client, app):
    upload_csv(client, '/import/tickets', TICKETS_HEADER
               + 'N1,100\nN2,200\nN3,100\nN4,200\n')
    upload_csv(client, '/import/handovers', HANDOVER_HEADER
               + 'JNEG,N1,N2,N3,N4\n')
    resp = client.post('/handovers/JNEG/settle', follow_redirects=True)
    assert '净重为负' in resp.get_data(as_text=True)
    assert settled(app) == {}


def test_ticket_import_conflict_rolls_back_whole_batch(client, app):
    balance_and_settle(client)

    # 一批里既有冲突改动，也有正常改动：整批退回，磅单全部保持原值
    resp = upload_csv(client, '/import/tickets',
                      TICKETS_HEADER
                      + 'S-G-001,52100\n'
                      + 'R-T-002,14900\n'
                      + 'S-G-009,1\n')
    html = resp.get_data(as_text=True)
    assert CONFLICT_FLASH in html
    assert 'J2026-001' in html and 'J2026-002' in html
    assert '本次导入已整批退回，磅单保持原值' in html

    assert ticket_weight(app, 'S-G-001') == 52000
    assert ticket_weight(app, 'R-T-002') == 15000
    assert ticket_weight(app, 'S-G-009') is None  # 同批正常行也不落库


def test_batch_gross_and_tare_changes_can_offset(client, app):
    # 只结算 J2026-001，J2026-002 保持未结算
    balance_and_settle(client, handovers=('J2026-001',))

    # J2026-001 收方毛重 +100、收方皮重 +100：收方净重不变 → 允许
    resp = upload_csv(client, '/import/tickets',
                      TICKETS_HEADER
                      + 'R-G-001,51900\n'
                      + 'R-T-001,15100\n')
    html = resp.get_data(as_text=True)
    assert '已导入/更新 2 张磅单' in html
    assert ticket_weight(app, 'R-G-001') == 51900
    assert ticket_weight(app, 'R-T-001') == 15100
    assert settled(app)['J2026-001']['receiver_net'] == 36800


def test_only_affected_settled_handover_is_checked(client, app):
    # 只结算 J2026-001；改动只影响未结算的 J2026-002 时允许
    balance_and_settle(client, handovers=('J2026-001',))
    resp = upload_csv(client, '/import/tickets',
                      TICKETS_HEADER + 'R-G-002,47900\n')
    html = resp.get_data(as_text=True)
    assert '已导入/更新 1 张磅单' in html and CONFLICT_FLASH not in html
    assert ticket_weight(app, 'R-G-002') == 47900


def test_handover_replacement_with_same_nets_allowed(client, app):
    balance_and_settle(client, handovers=('J2026-001',))

    # 换用另一组磅单，但两端净重仍是结算时的 36800 → 允许
    upload_csv(client, '/import/tickets',
               TICKETS_HEADER
               + 'S-G-001X,52000\nS-T-COMX,15200\n'
               + 'R-G-001X,51800\nR-T-001X,15000\n')
    resp = upload_csv(client, '/import/handovers',
                      HANDOVER_HEADER
                      + 'J2026-001,S-G-001X,S-T-COMX,R-G-001X,R-T-001X\n')
    html = resp.get_data(as_text=True)
    assert '已导入/更新 1 笔交接单' in html and CONFLICT_FLASH not in html

    refs = handover_refs(app)['J2026-001']
    assert refs['sender_gross_ticket'] == 'S-G-001X'
    assert settled(app)['J2026-001']['sender_net'] == 36800

    # 换票生效后，核查按新的磅单引用：改旧票不再冲突
    resp = upload_csv(client, '/import/tickets', TICKETS_HEADER + 'S-T-COM,15300\n')
    assert '已导入/更新 1 张磅单' in resp.get_data(as_text=True)
    assert ticket_weight(app, 'S-T-COM') == 15300

    # 改新票使净重偏离结算值 → 冲突并退回
    resp = upload_csv(client, '/import/tickets',
                      TICKETS_HEADER + 'S-T-COMX,15300\n')
    html = resp.get_data(as_text=True)
    assert CONFLICT_FLASH in html and 'J2026-001' in html
    assert ticket_weight(app, 'S-T-COMX') == 15200


def test_handover_replacement_with_different_net_conflict(client, app):
    balance_and_settle(client, handovers=('J2026-001',))
    upload_csv(client, '/import/tickets',
               TICKETS_HEADER
               + 'S-G-001Y,52000\nS-T-COMY,15100\n'
               + 'R-G-001Y,51800\nR-T-001Y,15000\n')
    # 发方净重 36900 ≠ 结算时 36800 → 整次退回，交接单保持原引用
    resp = upload_csv(client, '/import/handovers',
                      HANDOVER_HEADER
                      + 'J2026-001,S-G-001Y,S-T-COMY,R-G-001Y,R-T-001Y\n')
    html = resp.get_data(as_text=True)
    assert CONFLICT_FLASH in html and 'J2026-001' in html
    refs = handover_refs(app)['J2026-001']
    assert refs['sender_gross_ticket'] == 'S-G-001'

    # 同一批里另一笔合法的交接覆盖也一并退回
    resp = upload_csv(client, '/import/handovers',
                      HANDOVER_HEADER
                      + 'J2026-001,S-G-001Y,S-T-COMY,R-G-001Y,R-T-001Y\n'
                      + 'J2026-009,S-G-001,S-T-COM,R-G-001,R-T-001\n')
    assert 'J2026-009' not in handover_refs(app)


def test_confirm_correction_conflicts_with_settlement(client, app):
    """确认更正时若会改动已结算交接的净重，也按当时数据退回。"""
    balance_and_settle(client, handovers=('J2026-001',))
    # R-T-001 调 100 会让 J2026-001 收方净重变化且不平衡，复核退回
    resp = client.post('/confirm',
                       data={'ticket_no': 'R-T-001', 'new_weight': '15100'},
                       follow_redirects=True)
    html = resp.get_data(as_text=True)
    assert '已退回' in html
    assert ticket_weight(app, 'R-T-001') == 15000


def test_settled_handover_cannot_be_deleted_or_reset(client, app):
    balance_and_settle(client, handovers=('J2026-001',))
    resp = client.post('/handovers/J2026-001/delete', follow_redirects=True)
    assert '已结算，不能删除' in resp.get_data(as_text=True)
    assert 'J2026-001' in handover_refs(app)

    resp = client.post('/reset', follow_redirects=True)
    html = resp.get_data(as_text=True)
    assert '不能清空全部数据' in html and 'J2026-001' in html
    # 清空被拦截：数据仍在
    assert handover_refs(app)
    assert ticket_weight(app, 'S-T-COM') == 15200
    assert settled(app) != {}


def test_concurrent_settlement_is_seen_by_write_check(app, client):
    """另一个连接先占住写锁并提交结算；等待中的导入拿到锁后按已提交状态核查。"""
    import_sample(client)
    client.post('/confirm',
                data={'ticket_no': 'S-T-COM', 'new_weight': '15200'},
                follow_redirects=True)
    # 此时 J2026-001 尚未结算，结算由另一个连接在导入等待写锁期间提交

    db_path = app.config['DATABASE']
    # 预先建好另一个应用（避免 init_db 在建表时与外部写锁相撞）
    other_app = create_app({'TESTING': True, 'DATABASE': db_path,
                            'SECRET_KEY': 'test'})
    other_client = other_app.test_client()

    conn = sqlite3.connect(db_path, isolation_level=None, timeout=30)
    conn.execute('BEGIN IMMEDIATE')
    conn.execute(
        'INSERT INTO settlements (handover_no, sender_net_kg, receiver_net_kg)'
        ' VALUES (?, ?, ?)', ('J2026-001', 36800, 36800))

    result = {}

    def worker():
        result['resp'] = other_client.post(
            '/import/tickets',
            data={'file': (__import__('io').BytesIO(
                b'ticket_no,weight_kg\nS-T-COM,15400\n'), 'tickets.csv')},
            content_type='multipart/form-data',
            follow_redirects=True,
        )

    thread = threading.Thread(target=worker)
    thread.start()
    time.sleep(0.2)          # 让导入请求卡在 BEGIN IMMEDIATE 上
    conn.commit()             # 结算提交后导入才拿到写锁
    conn.close()
    thread.join(timeout=30)

    html = result['resp'].get_data(as_text=True)
    assert CONFLICT_FLASH in html and 'J2026-001' in html
    assert ticket_weight(app, 'S-T-COM') == 15200
