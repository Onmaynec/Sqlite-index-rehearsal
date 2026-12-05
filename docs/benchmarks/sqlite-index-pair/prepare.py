import json, sqlite3
from pathlib import Path
s=1729
def draw():
    global s
    s=(1664525*s+1013904223)%4294967296
    return s/4294967296
def rows():
    for stamp in range(120000):
        account=0 if draw()<.30 else 1+int(draw()*199)
        yield stamp+1,account,int(draw()<.10),stamp,'x'*64
with sqlite3.connect('events.sqlite') as db:
    db.execute('CREATE TABLE events(id INTEGER PRIMARY KEY, account INT, kind INT, stamp INT, payload TEXT)')
    db.executemany('INSERT INTO events VALUES(?,?,?,?,?)',rows())
    for account,expected in [(0,(35925,3651,119999)),(42,(413,56,119671))]:
        assert db.execute('SELECT count(*),sum(kind),max(stamp) FROM events WHERE account=?',(account,)).fetchone()==expected
    print('Fixture verified, SQLite',sqlite3.sqlite_version)
queries=[]
for a in (0,42):
    queries.extend([dict(name=f'recent-{a}',sql='SELECT id, stamp FROM events WHERE account=? ORDER BY stamp DESC LIMIT 20',params=[a],ordered=True),
        dict(name=f'count-{a}',sql='SELECT count(*) FROM events WHERE account=? AND kind=1',params=[a])])
writes=[dict(name='insert-3000',statements=[dict(sql='INSERT INTO events(account,kind,stamp,payload) SELECT account,kind,stamp+120000,payload FROM events WHERE id BETWEEN 1 AND 3000 ORDER BY id')],
    verify=[dict(name='row-count',sql='SELECT count(*) FROM events'),dict(name='new-rows',sql='SELECT id,account,kind,stamp,payload FROM events WHERE id>120000 ORDER BY id',ordered=True)])]
candidates=[]
for name,cols in [('A',['account','stamp']),('B',['account','kind']),('C',['account','kind','stamp'])]:
    candidates.append(dict(name=name,indexes=[dict(name='idx_'+name.lower(),table='events',columns=cols)]))
Path('workload.json').write_text(json.dumps(dict(runs=31,warmup=5,analyze=True,queries=queries,writes=writes,candidates=candidates),indent=2))
