"""压实质量本地快账：新压实随回执入账，旧凭证按作业面提交前沿逐步补录。

快账是 `compaction` 凭证的本地派生索引，源事实仍以实体日志为准。
`mass_ledger` 每张压实回执一行；`mass_frontier` 记录各作业面已核到的提交序号，
保证同一序号之前的本面凭证均已入账。补录进度随所在事务提交或回滚。
"""
import json
from fractions import Fraction


def record(tx, receipt, face, at, seq, mass):
    """把一张压实凭证入账；同一凭证重复入账被忽略。返回是否为新入账。"""
    cursor = tx.db.execute('INSERT OR IGNORE INTO mass_ledger VALUES(?,?,?,?,?)',
                           (receipt, face, at, seq, str(mass)))
    return cursor.rowcount > 0


def frontier(tx, face):
    row = tx.db.execute('SELECT seq FROM mass_frontier WHERE face=?', (face,)).fetchone()
    return row['seq'] if row else 0


def catchup(tx, face, horizon, quota=None):
    """把本面提交序号在 (frontier, horizon] 内的旧压实凭证补进快账。

    已随新回执入账的凭证和其他作业面的凭证不占用额度。quota 为本次最多
    补录的旧凭证条数，None 表示不限。返回本次补录进度；complete 为真表示
    班初截面所需的本面凭证已全部入账。
    """
    cursor = frontier(tx, face)
    processed = 0
    complete = True
    rows = tx.db.execute("SELECT id, seq, data FROM changes WHERE kind='compaction' AND seq>? AND seq<=? ORDER BY seq",
                         (cursor, horizon))
    for row in rows:
        data = json.loads(row['data'])
        known = tx.db.execute('SELECT 1 FROM mass_ledger WHERE receipt=?', (row['id'],)).fetchone()
        if data['face'] == face and not known:
            if quota is not None and processed >= quota:
                complete = False
                break
            record(tx, row['id'], face, data['at'], row['seq'], Fraction(data['mass']))
            processed += 1
        cursor = row['seq']
    tx.db.execute('INSERT OR REPLACE INTO mass_frontier VALUES(?,?)', (face, cursor))
    return {'face': face, 'processed': processed, 'complete': complete,
            'frontier': cursor, 'horizon': horizon}


def mass_at(tx, face, at):
    """快账中本面业务时刻不晚于 at 的已入账压实质量合计。"""
    rows = tx.db.execute('SELECT mass FROM mass_ledger WHERE face=? AND at<=?', (face, at))
    return sum((Fraction(row['mass']) for row in rows), Fraction(0))
