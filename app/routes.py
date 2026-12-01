import sqlite3

from flask import (Blueprint, current_app, flash, redirect, render_template,
                   request, send_from_directory, url_for)

from . import csvio, logic
from .db import (TxAborted, get_db, load_handovers, load_settlements,
                 load_tickets, write_transaction)

bp = Blueprint('main', __name__)

MAX_FLASH_ERRORS = 10


def _flash_errors(errors):
    for message in errors[:MAX_FLASH_ERRORS]:
        flash(message, 'error')
    if len(errors) > MAX_FLASH_ERRORS:
        flash(f'……另有 {len(errors) - MAX_FLASH_ERRORS} 条错误未显示', 'error')


def _discrepancies(db):
    tickets = load_tickets(db)
    handovers = load_handovers(db)
    rows = logic.compute_discrepancies(tickets, handovers)
    return tickets, handovers, [r for r in rows if r['diff'] != 0]


def _affected_by_handovers(new_records):
    """导入交接单时本次改动涉及的交接号：就是被覆盖导入的交接单本身。

    换票只改变该交接单引用的磅单，不会改变别的交接单的两端净重，
    因此其他已结算交接不在本次核查范围内。
    """
    return {record['handover_no'] for record in new_records}


def _affected_by_tickets(changed_tickets, handovers):
    """导入磅单时本次改动涉及的交接号：引用了这些磅单的全部交接。"""
    return {h['handover_no'] for h in handovers
            if any(h[field] in changed_tickets for field in logic.TICKET_FIELDS)}


@bp.route('/')
def index():
    db = get_db()
    tickets, handovers, discrepancies = _discrepancies(db)
    return render_template(
        'index.html',
        n_tickets=len(tickets),
        n_handovers=len(handovers),
        n_balanced=len(handovers) - len(discrepancies),
        discrepancies=discrepancies,
    )


@bp.route('/tickets')
def tickets():
    db = get_db()
    tickets = load_tickets(db)
    handovers = load_handovers(db)
    ref_counts = {no: 0 for no in tickets}
    for h in handovers:
        for field in logic.TICKET_FIELDS:
            ref_counts[h[field]] = ref_counts.get(h[field], 0) + 1
    rows = [{'ticket_no': no, 'weight_kg': tickets[no],
             'ref_count': ref_counts.get(no, 0)}
            for no in sorted(tickets)]
    # 已结算交接引用的磅单：后续只能整体覆盖导入（同批净重不变才放行）
    settled_tickets = {h[field] for h in handovers
                       if h['basis_sender_net'] is not None
                       for field in logic.TICKET_FIELDS}
    return render_template('tickets.html', rows=rows,
                           settled_tickets=settled_tickets)


@bp.route('/handovers')
def handovers():
    db = get_db()
    tickets = load_tickets(db)
    handovers = load_handovers(db)
    nets = {r['handover_no']: r
            for r in logic.compute_discrepancies(tickets, handovers)}
    return render_template('handovers.html', handovers=handovers, nets=nets)


@bp.route('/handovers/<handover_no>/settle', methods=['POST'])
def settle_handover(handover_no):
    """把两端净重相等且非负的交接单标为已结算，记下结算时的两端净重。"""
    db = get_db()
    with write_transaction(db):
        tickets = load_tickets(db)
        handovers = load_handovers(db)
        target = next((h for h in handovers if h['handover_no'] == handover_no),
                      None)
        if target is None:
            flash(f'交接单 {handover_no} 不存在', 'error')
            return redirect(url_for('main.handovers'))
        if target['basis_sender_net'] is not None:
            flash(f'交接单 {handover_no} 已结算，无需重复标记', 'info')
            return redirect(url_for('main.handovers'))

        sender, receiver = logic.handover_nets(tickets, target)
        if sender != receiver:
            flash(f'交接单 {handover_no} 两端净重不相等'
                  f'（发方 {sender} / 收方 {receiver} 公斤），不能结算', 'error')
            return redirect(url_for('main.handovers'))
        if sender < 0:
            flash(f'交接单 {handover_no} 净重为负（{sender} 公斤），不能结算',
                  'error')
            return redirect(url_for('main.handovers'))

        db.execute(
            'INSERT INTO settlements (handover_no, sender_net_kg,'
            ' receiver_net_kg) VALUES (?, ?, ?)',
            (handover_no, sender, receiver))
    flash(f'已结算交接单 {handover_no}：发方 {sender} / 收方 {receiver} 公斤',
          'success')
    return redirect(url_for('main.handovers'))


@bp.route('/handovers', methods=['POST'])
def add_handover():
    """补录交接单。"""
    db = get_db()
    form = {field: request.form.get(field, '').strip()
            for field in ('handover_no',) + logic.TICKET_FIELDS}
    if not all(form.values()):
        flash('请填写交接号以及发收两端的毛重、皮重磅单号', 'error')
        return redirect(url_for('main.handovers'))

    with write_transaction(db):
        known = set(load_tickets(db))
        missing = sorted({form[f] for f in logic.TICKET_FIELDS} - known)
        if missing:
            flash('以下磅单不存在，请先导入磅单：' + '、'.join(missing), 'error')
            return redirect(url_for('main.handovers'))

        try:
            db.execute(
                'INSERT INTO handovers (handover_no, sender_gross_ticket,'
                ' sender_tare_ticket, receiver_gross_ticket, receiver_tare_ticket)'
                ' VALUES (?, ?, ?, ?, ?)',
                (form['handover_no'], form['sender_gross_ticket'],
                 form['sender_tare_ticket'], form['receiver_gross_ticket'],
                 form['receiver_tare_ticket']))
        except sqlite3.IntegrityError:
            flash(f"交接单 {form['handover_no']} 已存在；"
                  '如需修改请修正 CSV 后重新导入（按交接号覆盖）', 'error')
            return redirect(url_for('main.handovers'))

    flash(f"已补录交接单 {form['handover_no']}", 'success')
    return redirect(url_for('main.handovers'))


@bp.route('/handovers/<handover_no>/delete', methods=['POST'])
def delete_handover(handover_no):
    """删除补录错误的交接单（演示辅助）。已结算交接单不许删除。"""
    db = get_db()
    with write_transaction(db):
        settled = load_settlements(db)
        if handover_no in settled:
            flash(f'交接单 {handover_no} 已结算，不能删除', 'error')
            return redirect(url_for('main.handovers'))
        cursor = db.execute('DELETE FROM handovers WHERE handover_no = ?',
                            (handover_no,))
        if cursor.rowcount:
            flash(f'已删除交接单 {handover_no}', 'info')
        else:
            flash(f'交接单 {handover_no} 不存在', 'error')
    return redirect(url_for('main.handovers'))


@bp.route('/import')
def import_page():
    return render_template('import.html')


def _read_upload(field):
    file = request.files.get(field)
    if file is None or file.filename == '':
        flash('请选择要上传的 CSV 文件', 'error')
        return None
    try:
        return file.read().decode('utf-8-sig')
    except UnicodeDecodeError:
        flash('文件编码不是 UTF-8，请另存为 UTF-8 后重试', 'error')
        return None


@bp.route('/import/tickets', methods=['POST'])
def import_tickets():
    text = _read_upload('file')
    if text is None:
        return redirect(url_for('main.import_page'))
    rows, errors = csvio.parse_tickets_csv(text)
    if rows:
        db = get_db()
        conflicts = []
        with write_transaction(db):
            current = load_tickets(db)
            handovers = load_handovers(db)
            settlements = load_settlements(db)
            # 本次实际改动的磅单（同值覆盖不涉及任何变化）
            changed = {no for no, weight in rows
                       if current.get(no) != weight}
            affected = _affected_by_tickets(changed, handovers)
            # 先按“本次全部有效行入库后”的结果判断，同批毛重/皮重的
            # 变化可以在净重上抵消；有冲突则整批回退，磅单照旧。
            simulated = dict(current)
            simulated.update(dict(rows))
            conflicts = logic.settlement_conflicts(
                simulated, handovers, settlements, affected)
            if conflicts:
                raise TxAborted
            db.executemany(
                'INSERT INTO tickets (ticket_no, weight_kg) VALUES (?, ?)'
                ' ON CONFLICT(ticket_no) DO UPDATE SET'
                ' weight_kg = excluded.weight_kg',
                rows)
        if conflicts:
            _flash_errors([logic.conflict_message(conflicts)
                           + '。本次导入已整批退回，磅单保持原值。'])
        else:
            flash(f'已导入/更新 {len(rows)} 张磅单', 'success')
    _flash_errors(errors)
    return redirect(url_for('main.tickets'))


@bp.route('/import/handovers', methods=['POST'])
def import_handovers():
    text = _read_upload('file')
    if text is None:
        return redirect(url_for('main.import_page'))
    rows, errors = csvio.parse_handovers_csv(text)
    db = get_db()
    conflicts = []
    with write_transaction(db):
        known = set(load_tickets(db))
        valid = []
        for record in rows:
            missing = sorted({record[f] for f in logic.TICKET_FIELDS} - known)
            if missing:
                errors.append(f"交接单 {record['handover_no']}：磅单不存在 "
                              + '、'.join(missing) + '，已跳过')
            else:
                valid.append(record)
        if valid:
            old_handovers = load_handovers(db)
            settlements = load_settlements(db)
            tickets = load_tickets(db)
            # 按覆盖后的全部交接单（换票按新的磅单引用）模拟核查
            simulated = {h['handover_no']: h for h in old_handovers}
            simulated.update({r['handover_no']: r for r in valid})
            affected = _affected_by_handovers(valid)
            conflicts = logic.settlement_conflicts(
                tickets, list(simulated.values()), settlements, affected)
            if conflicts:
                raise TxAborted

            db.executemany(
                'INSERT INTO handovers (handover_no, sender_gross_ticket,'
                ' sender_tare_ticket, receiver_gross_ticket, receiver_tare_ticket)'
                ' VALUES (:handover_no, :sender_gross_ticket, :sender_tare_ticket,'
                ' :receiver_gross_ticket, :receiver_tare_ticket)'
                ' ON CONFLICT(handover_no) DO UPDATE SET'
                ' sender_gross_ticket = excluded.sender_gross_ticket,'
                ' sender_tare_ticket = excluded.sender_tare_ticket,'
                ' receiver_gross_ticket = excluded.receiver_gross_ticket,'
                ' receiver_tare_ticket = excluded.receiver_tare_ticket',
                valid)
            flash(f'已导入/更新 {len(valid)} 笔交接单', 'success')
    if conflicts:
        _flash_errors([logic.conflict_message(conflicts)
                       + '。本次导入已整批退回，交接单保持原样。'])
    _flash_errors(errors)
    return redirect(url_for('main.handovers'))



@bp.route('/sample/<path:filename>')
def sample_file(filename):
    return send_from_directory(current_app.config['SAMPLE_DATA_DIR'],
                               filename, as_attachment=True)


@bp.route('/trial')
def trial():
    """试算：基于当前全部数据计算单磅单更正候选（只读，不落库）。"""
    db = get_db()
    tickets, handovers, discrepancies = _discrepancies(db)
    candidates = logic.find_candidates(tickets, handovers) if discrepancies else []
    return render_template('trial.html', discrepancies=discrepancies,
                           candidates=candidates)


@bp.route('/confirm', methods=['POST'])
def confirm():
    """确认候选：按当时全部交接单复核，成立则保存更正，否则退回。"""
    db = get_db()
    ticket_no = request.form.get('ticket_no', '').strip()
    try:
        new_weight = int(request.form.get('new_weight', '').strip())
    except ValueError:
        flash('建议重量格式不正确', 'error')
        return redirect(url_for('main.trial'))

    applied = False
    outcome = ''          # 'applied' / 'rejected' / 'unknown' / 'unchanged'
    reason = ''
    old_weight = None
    with write_transaction(db):
        # 拿到写锁后按“当时已提交”的数据再核查一次，避免与并发写入交错。
        tickets = load_tickets(db)
        handovers = load_handovers(db)
        settlements = load_settlements(db)
        if ticket_no not in tickets:
            outcome = 'unknown'
            raise TxAborted
        old_weight = tickets[ticket_no]
        if old_weight == new_weight:
            outcome = 'unchanged'
            raise TxAborted
        ok, reason = logic.validate_correction(tickets, handovers,
                                               ticket_no, new_weight)
        simulated = dict(tickets)
        simulated[ticket_no] = new_weight
        conflicts = logic.settlement_conflicts(
            simulated, handovers, settlements,
            _affected_by_tickets({ticket_no}, handovers))
        if ok and not conflicts:
            db.execute('UPDATE tickets SET weight_kg = ? WHERE ticket_no = ?',
                       (new_weight, ticket_no))
            db.execute(
                'INSERT INTO corrections (ticket_no, old_weight_kg,'
                ' new_weight_kg, status, reason) VALUES (?, ?, ?, ?, ?)',
                (ticket_no, old_weight, new_weight, 'applied', ''))
            outcome = 'applied'
        else:
            if conflicts:
                reason = logic.conflict_message(conflicts)
            db.execute(
                'INSERT INTO corrections (ticket_no, old_weight_kg,'
                ' new_weight_kg, status, reason) VALUES (?, ?, ?, ?, ?)',
                (ticket_no, old_weight, new_weight, 'rejected', reason))
            outcome = 'rejected'

    if outcome == 'unknown':
        flash(f'磅单 {ticket_no} 不存在', 'error')
        return redirect(url_for('main.trial'))
    if outcome == 'unchanged':
        flash(f'磅单 {ticket_no} 当前重量已是 {new_weight} 公斤，无需重复更正',
              'info')
        return redirect(url_for('main.corrections'))
    if outcome == 'applied':
        flash(f'已保存更正：磅单 {ticket_no} '
              f'{old_weight} → {new_weight} 公斤', 'success')
        return redirect(url_for('main.corrections'))
    flash(f'已退回：{reason}。仍使用原磅单重量 {old_weight} 公斤。', 'error')
    return redirect(url_for('main.trial'))


@bp.route('/corrections')
def corrections():
    db = get_db()
    rows = db.execute(
        'SELECT id, ticket_no, old_weight_kg, new_weight_kg, status, reason,'
        ' created_at FROM corrections ORDER BY id DESC').fetchall()
    return render_template('corrections.html', rows=rows)


@bp.route('/reset', methods=['POST'])
def reset():
    """清空全部数据（演示辅助）。存在已结算交接时拒绝清空。"""
    db = get_db()
    blocked = set()
    with write_transaction(db):
        blocked = set(load_settlements(db))
        if blocked:
            raise TxAborted
        db.execute('DELETE FROM corrections')
        db.execute('DELETE FROM handovers')
        db.execute('DELETE FROM tickets')
    if blocked:
        flash('存在已结算交接（' + '、'.join(sorted(blocked))
              + '），不能清空全部数据；请先处理已结算交接', 'error')
    else:
        flash('已清空全部数据', 'info')
    return redirect(url_for('main.import_page'))
