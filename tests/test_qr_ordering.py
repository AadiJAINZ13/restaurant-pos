"""QR integration checks through the real Uvicorn entry point, synthetic data only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

CODE = Path(__file__).resolve().parents[1] / 'app'
PIN = '48392751'
HOST = 'qr.test.invalid'
ORIGIN = 'https://' + HOST


def main(root):
    data = root / 'live'
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    env = dict(os.environ, HOTEL_DATA_DIR=str(data), HOTEL_PUBLIC_ORIGIN=ORIGIN, HOTEL_PORT=str(port))
    subprocess.run([sys.executable, str(CODE/'server_admin.py'), 'init', '--data', str(data)], input=PIN+'\n'+PIN+'\n', text=True, check=True, capture_output=True)
    logs = (root/'server.log').open('w+')
    process = subprocess.Popen([sys.executable, str(CODE/'production_server.py')], env=env, cwd=CODE, stdout=logs, stderr=logs)
    instance = ''

    def api(path, payload=None, session=None, guest=None, expected=200, origin=ORIGIN, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
        body = json.dumps(payload).encode() if payload is not None else None
        h = {'Host': HOST}
        if payload is not None:
            h.update({'Content-Type': 'application/json', 'Origin': origin,
                      'X-Hotel-Client-Version': '0.20.0', 'X-Hotel-Instance': instance})
        if session:
            h['Cookie'] = session['cookie']
            h['X-Hotel-Account'] = str(session['id'])
        if guest:
            h['Authorization'] = 'Bearer '+guest
        h.update(headers or {})
        conn.request('POST' if body else 'GET', '/api/'+path, body, h)
        response = conn.getresponse()
        raw = response.read()
        actual = response.status
        response_headers = response.headers
        conn.close()
        assert actual == expected, (path, actual, raw[:400])
        if 'application/json' in response_headers.get('Content-Type', ''):
            return json.loads(raw), response_headers
        return raw, response_headers

    def write(action, **fields):
        return api('qr-staff', {'action': action, 'request_key': str(uuid.uuid4()), **fields}, session=manager)[0]

    def login(name, pin=PIN):
        value, h = api('login', {'username': name, 'pin': pin})
        return {'cookie': h['Set-Cookie'].split(';')[0], 'id': value['user']['id']}

    try:
        for attempt in range(80):
            try:
                health = api('health')[0]
                break
            except ConnectionError:
                time.sleep(.1)
        else:
            raise AssertionError('Server did not start')
        instance = health['install_id']
        manager = login('manager')
        assert health['qr_ordering_v1']
        assert not api('qr-staff', session=manager)[0]['enabled']
        api('qr-staff', expected=401)
        for role in ('waiter', 'kitchen', 'cashier'):
            eid = api('record-write', {'request_key': str(uuid.uuid4()), 'path': 'employees', 'data': {'name': 'QR '+role, 'job': role, 'joined': '2026-01-01', 'salary_paise': 100}}, session=manager)[0]['id']
            api('access-manage', {'op':'create','employee_id':eid,'username':role+'.qr','role':role,'pin':PIN}, session=manager)
            user = login(role+'.qr')
            api('auth-change-pin', {'current_pin':PIN,'new_pin':'62734918'}, session=user)
        waiter = login('waiter.qr','62734918')
        kitchen = login('kitchen.qr','62734918')
        cashier = login('cashier.qr','62734918')
        api('qr-staff', session=kitchen, expected=403)
        api('qr-staff', {'action':'enable','enabled':True,'request_key':str(uuid.uuid4())}, session=waiter, expected=403)
        item = api('record-write', {'request_key': str(uuid.uuid4()), 'path': 'menu', 'data': {'name':'QR meal <test>','category':'Food','price_paise':10000}}, session=manager)[0]['id']
        write('register',table=1)
        write('register',table=2)
        api('qr-staff', {'action':'start','table':1,'guests':2,'expected_session_id':None,'request_key':str(uuid.uuid4())}, session=waiter, expected=409)
        write('enable',enabled=True)
        write('start',table=1,guests=2,expected_session_id=None)
        write('start',table=2,guests=2,expected_session_id=None)
        floor=next(r for r in api('state',session=manager)[0]['floor_service'] if r['table_id']==1)
        assert floor['phase']=='seated' and floor['guest_count']==2
        write('register',table=3);write('start',table=3,guests=1,expected_session_id=None)
        third=next(t for t in api('qr-staff',session=manager)[0]['tables'] if t['table_id']==3)
        write('end',table=3,expected_session_id=third['session']['id'])
        floor=next(r for r in api('state',session=manager)[0]['floor_service'] if r['table_id']==3)
        assert floor['visit_id'] is None and floor['phase']=='available'
        print('PASS: empty QR seating occupies base floor; ending unused session releases it',flush=True)

        staff = api('qr-staff', session=waiter)[0]
        table = staff['tables'][0]
        table2 = staff['tables'][1]
        assert 'token' not in table['session']
        table_token = table['url'].split('#')[1]
        menu = api('qr-public/menu', {'table_token':table_token})[0]
        assert menu['table']==1 and menu['ordering_open']
        assert 'visits' not in menu and 'staff' not in menu
        api('qr-public/menu', {'table_token':table_token}, origin='https://evil.invalid', expected=403)
        api('qr-public/join', {'table_token':table_token,'code':'000000'}, expected=403)
        guest = api('qr-public/join', {'table_token':table_token,'code':table['session']['join_code']})[0]['token']
        guest2 = api('qr-public/join', {'table_token':table2['url'].split('#')[1],'code':table2['session']['join_code']})[0]['token']
        draft={'request_key':str(uuid.uuid4()),'items':[{'id':item,'qty':2,'note':'No chilli','expected_unit_paise':10000}]}
        proposal = api('qr-public/order', draft, guest=guest)[0]
        assert api('qr-public/order', draft, guest=guest)[0]['id']==proposal['id']
        api('qr-public/order', {**draft,'items':[{**draft['items'][0],'qty':3}]}, guest=guest, expected=409)
        before = api('state',session=manager)[0]
        assert not before['visits'][0]['tickets'] if 'tickets' in before['visits'][0] else True
        with sqlite3.connect(data/'hotel.db') as db:
            assert db.execute('SELECT COUNT(*) FROM tickets').fetchone()[0]==0
        assert not api('qr-public/status', guest=guest2)[0]['requests']
        api('qr-public/status', expected=401)
        api('qr-public/bill',{},guest=guest,expected=409)
        print('PASS: disabled by default, roles, table privacy, origin, join, pending proposals and guest replay',flush=True)
        actions=[{'action':'accept','id':proposal['id'],'request_key':str(uuid.uuid4())} for _ in range(2)]
        def approve(payload):
            conn=http.client.HTTPConnection('127.0.0.1',port,timeout=15)
            conn.request('POST','/api/qr-staff',json.dumps(payload),{'Host':HOST,'Origin':ORIGIN,'Content-Type':'application/json','Cookie':waiter['cookie'],'X-Hotel-Account':str(waiter['id']),'X-Hotel-Client-Version':'0.20.0','X-Hotel-Instance':instance})
            r=conn.getresponse();result=(r.status,json.loads(r.read()));conn.close();return result
        with ThreadPoolExecutor(max_workers=2) as pool:
            accepted=list(pool.map(approve,actions))
        assert sorted(x[0] for x in accepted)==[200,409],accepted
        winner=next(i for i,r in enumerate(accepted) if r[0]==200)
        replayed=api('qr-staff',actions[winner],session=waiter)[0]
        ticket=replayed['ticket_id']
        with sqlite3.connect(data/'hotel.db') as db:
            assert db.execute('SELECT COUNT(*) FROM tickets').fetchone()[0]==1
            assert db.execute('SELECT COUNT(*) FROM lines').fetchone()[0]==1
        assert api('qr-public/status',guest=guest)[0]['tickets'][0]['items'][0]['note']=='No chilli'
        state=api('state',session=manager)[0]
        visit=next(v for v in state['visits'] if v['table_no']==1)
        settle={'request_key':str(uuid.uuid4()),'visit_id':visit['id'],'table':1,'expected_revision':visit['revision'],'expected_total_paise':20000,'payment':'Cash'}
        api('settle',settle,session=cashier,expected=409)
        for status in ('preparing','ready'):
            api('status',{'ticket_id':ticket,'status':status},session=kitchen)
        ready=next(t for t in api('service',session=waiter)[0]['tickets'] if t['id']==ticket)
        api('served',{'request_key':str(uuid.uuid4()),'ticket_id':ticket,'ready_cycle':ready['ready_cycle']},session=waiter)
        pending=api('qr-public/order',{'request_key':str(uuid.uuid4()),'items':draft['items']},guest=guest)[0]
        visit=next(v for v in api('state',session=manager)[0]['visits'] if v['table_no']==1)
        settle.update(request_key=str(uuid.uuid4()),expected_revision=visit['revision'])
        api('settle',settle,session=cashier,expected=409)
        write('reject',id=pending['id'],reason='Please review the menu')
        api('qr-public/bill',{},guest=guest)
        api('qr-public/order',{'request_key':str(uuid.uuid4()),'items':draft['items']},guest=guest,expected=409)
        receipt=api('settle',settle,session=cashier)[0]
        bill=api('qr-public/status',guest=guest)[0]
        assert not bill['ordering_open'] and bill['bill']['number']==receipt['invoice_number']
        assert bill['bill']['total_paise']==20000 and bill['bill']['received_paise']==20000
        assert bill['bill']['payments']==[{'method':'Cash','amount_paise':20000}]
        assert 'customer' not in bill['bill'] and 'issued_by_role' not in bill['bill']
        api('qr-public/order',{'request_key':str(uuid.uuid4()),'items':draft['items']},guest=guest,expected=409)
        print('PASS: concurrent waiter approval, exact-one kitchen ticket, service/billing gates and scoped paid receipt',flush=True)
        for action in ('depart','clean'):
            f=next(t for t in api('state',session=manager)[0]['floor_service'] if t['table_id']==1)
            api('floor-action',{'request_key':str(uuid.uuid4()),'table_id':1,'expected_revision':f['revision'],'expected_visit_id':f['visit_id'],'action':action},session=waiter)
        write('start',table=1,guests=3,expected_session_id=None)
        current=api('qr-staff',session=manager)[0]['tables'][0]['session']
        assert current['id']!=table['session']['id']
        api('qr-staff',{'action':'end','table':1,'expected_session_id':table['session']['id'],'request_key':str(uuid.uuid4())},session=waiter,expected=409)
        assert api('qr-public/status',guest=guest)[0]['bill']['number']==receipt['invoice_number']
        new_guest=api('qr-public/join',{'table_token':table_token,'code':current['join_code']})[0]['token']
        assert not api('qr-public/status',guest=new_guest)[0]['tickets']
        write('rotate',table=1,expected_session_id=current['id'])
        api('qr-public/menu',{'table_token':table_token},expected=404)
        assert not api('qr-public/status',guest=new_guest)[0]['ordering_open']
        print('PASS: table turnover, stale staff session rejection, old-party isolation and QR replacement',flush=True)
        # Stale price and expiry checks on table 2.
        with sqlite3.connect(data/'hotel.db') as db:
            db.execute('UPDATE menu SET price_paise=11000 WHERE id=?',(item,))
        api('qr-public/order',{'request_key':str(uuid.uuid4()),'items':draft['items']},guest=guest2,expected=409)
        with sqlite3.connect(data/'hotel.db') as db:
            db.execute('UPDATE qr_sessions SET expires_at=? WHERE table_id=2',(int(time.time())-1,))
        api('qr-public/order',{'request_key':str(uuid.uuid4()),'items':draft['items']},guest=guest2,expected=409)
        write('enable',enabled=False)
        assert not api('qr-staff',session=manager)[0]['enabled']
        print('PASS: price revalidation, session expiry and manager off switch',flush=True)
        # New tables are retained in the verified encrypted backup and restore.
        spool=root/'spool';key=root/'key'
        subprocess.run([sys.executable,str(CODE/'server_admin.py'),'backup-setup','--data',str(data),'--spool',str(spool),'--key',str(key)],check=True,capture_output=True)
        subprocess.run([sys.executable,str(CODE/'backup_tool.py'),'worker'],env=env,cwd=CODE,check=True,capture_output=True)
        archive=sorted(spool.glob('**/*.hbackup'))[-1]
        restored=root/'restored'
        subprocess.run([sys.executable,str(CODE/'server_admin.py'),'restore','--data',str(restored),'--port','8041','--archive',str(archive),'--key',str(key)],check=True,capture_output=True)
        with sqlite3.connect(data/'hotel.db') as a,sqlite3.connect(restored/'hotel.db') as b:
            for table_name in ('qr_tables','qr_proposals','qr_actions','invoices','bill_receipts'):
                assert a.execute('SELECT * FROM '+table_name).fetchall()==b.execute('SELECT * FROM '+table_name).fetchall(),table_name
            assert b.execute('SELECT COUNT(*) FROM qr_sessions WHERE ended=0').fetchone()[0]==0
            assert not set(r[0] for r in a.execute('SELECT token FROM qr_sessions')) & set(r[0] for r in b.execute('SELECT token FROM qr_sessions'))
        print('PASS: QR records, invoice and payment survive restore; guest tokens revoked and QR disabled',flush=True)
    finally:
        process.terminate()
        process.wait(timeout=10)
        logs.close()


if __name__=='__main__':
    with tempfile.TemporaryDirectory(prefix='qr-ordering-test-') as temp:
        main(Path(temp))
