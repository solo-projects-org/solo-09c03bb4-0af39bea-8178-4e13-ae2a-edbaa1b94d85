import os
import sqlite3
from contextlib import contextmanager

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    ticket_no  TEXT PRIMARY KEY,
    weight_kg  INTEGER NOT NULL CHECK (weight_kg >= 0)
);

CREATE TABLE IF NOT EXISTS handovers (
    handover_no            TEXT PRIMARY KEY,
    sender_gross_ticket    TEXT NOT NULL REFERENCES tickets (ticket_no),
    sender_tare_ticket     TEXT NOT NULL REFERENCES tickets (ticket_no),
    receiver_gross_ticket  TEXT NOT NULL REFERENCES tickets (ticket_no),
    receiver_tare_ticket   TEXT NOT NULL REFERENCES tickets (ticket_no),
    created_at             TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS settlements (
    handover_no     TEXT PRIMARY KEY
                    REFERENCES handovers (handover_no) ON DELETE RESTRICT,
    sender_net_kg   INTEGER NOT NULL CHECK (sender_net_kg >= 0),
    receiver_net_kg INTEGER NOT NULL CHECK (receiver_net_kg >= 0),
    settled_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS corrections (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_no      TEXT NOT NULL,
    old_weight_kg  INTEGER NOT NULL,
    new_weight_kg  INTEGER NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('applied', 'rejected')),
    reason         TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
"""


def get_db():
    if 'db' not in g:
        path = current_app.config['DATABASE']
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        # isolation_level=None：事务边界完全由 write_transaction 控制，
        # 避免隐式事务与显式 BEGIN IMMEDIATE 混用。
        conn = sqlite3.connect(path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys = ON')
        conn.execute('PRAGMA busy_timeout = 30000')
        g.db = conn
    return g.db


class TxAborted(Exception):
    """在 write_transaction 内主动放弃本次写入，事务整体回退。"""


@contextmanager
def write_transaction(conn):
    """显式写事务：先取得写锁（BEGIN IMMEDIATE），再读已提交状态做核查。

    SQLite 在同一时刻只允许一个写事务。这样结算、导入、确认、删除等操作
    会串行执行：后到的操作在拿到锁之后才读取数据，因此核查依据一定是
    当时已提交的最新状态，而不是请求开始时可能已经过期的快照。
    """
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield conn
    except TxAborted:
        conn.rollback()
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()


def close_db(exception=None):
    conn = g.pop('db', None)
    if conn is not None:
        conn.close()


def init_db():
    conn = get_db()
    conn.executescript(SCHEMA)
    conn.commit()


def init_app(app):
    app.teardown_appcontext(close_db)
    with app.app_context():
        init_db()


def load_tickets(conn):
    """返回 {磅单号: 当前重量(整数公斤)}。"""
    rows = conn.execute('SELECT ticket_no, weight_kg FROM tickets').fetchall()
    return {row['ticket_no']: row['weight_kg'] for row in rows}


def load_handovers(conn):
    """返回交接单 dict 列表（含四个磅单号字段），按交接号排序。

    已结算的交接单附带 basis_sender_net / basis_receiver_net 字段
    （结算时的两端净重），供后续核查比对。
    """
    rows = conn.execute(
        'SELECT h.handover_no, h.sender_gross_ticket, h.sender_tare_ticket,'
        '       h.receiver_gross_ticket, h.receiver_tare_ticket, h.created_at,'
        '       s.sender_net_kg AS basis_sender_net,'
        '       s.receiver_net_kg AS basis_receiver_net'
        ' FROM handovers h'
        ' LEFT JOIN settlements s ON s.handover_no = h.handover_no'
        ' ORDER BY h.handover_no'
    ).fetchall()
    return [dict(row) for row in rows]


def load_settlements(conn):
    """返回 {交接号: {sender_net, receiver_net, settled_at}}，仅已结算交接。"""
    rows = conn.execute(
        'SELECT handover_no, sender_net_kg, receiver_net_kg, settled_at'
        ' FROM settlements').fetchall()
    return {row['handover_no']: {
        'sender_net': row['sender_net_kg'],
        'receiver_net': row['receiver_net_kg'],
        'settled_at': row['settled_at'],
    } for row in rows}
