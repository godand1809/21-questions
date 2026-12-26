"""API smoke test. Run: python tests/smoke_test.py (uses a temporary database)."""
import os,sys,tempfile,time,threading,stat,sqlite3,json
d=tempfile.mkdtemp(); os.environ['Q21_DB_PATH']=d+'/t.db'
sys.path.insert(0,os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); import app as A
A.MAX_TRIES_PER_MINUTE=1000  # The limit itself is tested at the end
def C(): return A.app.test_client()
c=C()
def P(path,tok=None,**b): return c.post('/api/rooms'+path,json=b,headers={'X-Player-Token':tok or ''})
def G(code,tok): return c.get(f'/api/rooms/{code}/state',headers={'X-Player-Token':tok})
packs=c.get('/api/packs').json; print([(p['id'],p['count']) for p in packs]); assert packs[-1]['count']==123==len({x['text'] for x in A.ALL_CURATED})
x=P('',name='<b>A',pack_id='rather'); assert x.status_code==201; x=x.json; k=x['state']['code'];t1=x['token']
t2=P(f'/{k}/join',name='B').json['token']; assert P(f'/{k}/join').status_code==409
assert P(f'/{k}/join',token=t2).json['role']=='p2'
assert G(k,'bad').status_code==403 and G(k,'').status_code==403 and G('ZZZZZZ',t1).status_code==404
def rnd():
    q=G(k,t1).json['current']['id']
    assert P(f'/{k}/react',t1,id=q,emoji='🔥').status_code==400
    s=P(f'/{k}/answer',t1,answer='secret').json; o=G(k,t2).json['current']
    assert o['partner_answer'] is None and o['partner_submitted'] and 'secret' not in json.dumps(o)
    P(f'/{k}/answer',t2,answer='mine'); return q
q=rnd()
assert P(f'/{k}/react',t1,id=q,emoji='<x>').status_code==400
assert P(f'/{k}/react','no',id=q,emoji='🔥').status_code==403
P(f'/{k}/react',t1,id=q,emoji='❤️'); o=G(k,t2).json['current']; assert o['partner_reaction']=='❤️' and o['my_reaction'] is None
P(f'/{k}/react',t1,id=q,emoji=''); assert G(k,t2).json['current']['partner_reaction'] is None
P(f'/{k}/draw',t1); assert P(f'/{k}/react',t2,id=q,emoji='👏').json['history'][0]['my_reaction']=='👏'
assert P(f'/{k}/favorite',t1,id=q).json['favorites_count']==1
for i in range(20): rnd(); s=P(f'/{k}/draw',t1).json
assert s['status']=='recap' and len({h['text'] for h in s['history']})==21
raw=open(d+'/t.db','rb').read(); assert t1.encode() not in raw and b'secret' in raw
assert stat.S_IMODE(os.stat(d+'/t.db').st_mode)==0o600
# hostile input
assert c.post('/api/rooms',json=[1]).status_code==201
assert P('',name='x'*20000).status_code==413
assert G(k,'t\xe9').status_code==403
assert c.get('/').headers['Content-Security-Policy'] and G(k,t1).headers['Cache-Control']=='no-store'
# no inline scripts: the page loads /app.js and the policy forbids inline code
pg=c.get('/'); csp=pg.headers['Content-Security-Policy']; js=c.get('/app.js')
assert "script-src 'self';" in csp and "frame-ancestors 'none'" in csp and 'max-age=' in pg.headers['Strict-Transport-Security']
assert b'<script src="/app.js"></script>' in pg.data and pg.data.count(b'<script')==1
assert js.status_code==200 and js.mimetype=='application/javascript' and b'init();' in js.data and b'__REACTIONS_JSON__' not in js.data
# restart
A.default_store.conn.close(); A.default_store.conn=None; assert G(k,t1).json['answered_count']==21
# concurrency: no lost updates
r=P('',name='c').json; kk,tt=r['state']['code'],r['token']; P(f'/{kk}/join')
def w():
    cc=C()
    for _ in range(25): cc.post(f'/api/rooms/{kk}/restart',json={},headers={'X-Player-Token':tt})
T=[threading.Thread(target=w) for _ in range(8)];[z.start() for z in T];[z.join() for z in T]
assert G(kk,tt).json['round']==201
# expiry + erase
ttl=A.ROOM_TTL_SECONDS; A.ROOM_TTL_SECONDS=0.0; time.sleep(.05)
assert G(k,t1).status_code==404; P('',name='z'); assert b'secret' not in open(d+'/t.db','rb').read()
# a full server refuses new rooms instead of erasing live ones
A.ROOM_TTL_SECONDS=ttl; A.MAX_ROOMS=5
r=P('',name='keep').json; kc,kt=r['state']['code'],r['token']
st=[P('').status_code for _ in range(8)]
assert st.count(201)==3 and st.count(503)==5 and G(kc,kt).status_code==200
assert A.default_store.conn.execute('select count(*) from rooms').fetchone()[0]==5
# tokens are read from the header only, never from the address
assert c.get(f'/api/rooms/{kc}/state?token={kt}').status_code==403
# per-visitor limit on creating and joining
A.default_store.conn.execute('delete from tries'); A.MAX_TRIES_PER_MINUTE=2
assert [P('/ZZZZZZ/join').status_code for _ in range(3)]==[404,404,429]
print('API PASS')
