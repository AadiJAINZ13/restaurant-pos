"""Linux smoke test against the real entry point, using synthetic restaurant data."""
from contextlib import contextmanager
from pathlib import Path
import hashlib
import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

CODE = Path(__file__).resolve().parents[1] / 'app'
PIN = '48502973'
ORIGIN = 'https://pos.test.invalid'
HOST = 'pos.test.invalid'


def run(*args, env=None, **kw):
    return subprocess.run([sys.executable, *(str(a) for a in args)], env=env,
                          check=True, text=True, capture_output=True, **kw)


def main(root):
    data, spool, key = root / 'live', root / 'spool', root / 'recovery-key'
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, HOTEL_DATA_DIR=str(data), HOTEL_PORT=str(port), HOTEL_PUBLIC_ORIGIN=ORIGIN)
    manifest = json.loads((CODE / 'release.json').read_text())['files']
    assert all(hashlib.sha256((CODE / n).read_bytes()).hexdigest() == h for n,h in manifest.items())
    run(CODE / 'server_admin.py', 'init', '--data', data, '--port', port, input=f'{PIN}\n{PIN}\n')
    run(CODE / 'server_admin.py', 'backup-setup', '--data', data, '--spool', spool, '--key', key)
    with sqlite3.connect(data / 'hotel.db') as db:
        assert db.execute('SELECT COUNT(*) FROM menu').fetchone()[0] == 0
    print('PASS: private terminal bootstrap, empty menu, separate data and manifest hashes', flush=True)

    @contextmanager
    def server(active_env):
        with (root / 'server.log').open('w+') as log:
            proc = subprocess.Popen([sys.executable, str(CODE / 'production_server.py')], cwd=CODE, env=active_env,
                                    stdout=log, stderr=log)
            try:
                for _ in range(100):
                    if proc.poll() is not None:
                        break
                    try:
                        if request('readyz', prefix='')[0] == 200:
                            break
                    except OSError:
                        time.sleep(.1)
                else:
                    raise AssertionError('Server did not start in time')
                if proc.poll() is not None:
                    log.seek(0)
                    raise AssertionError(log.read())
                yield
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(12)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()

    def request(path, data=None, session=None, origin=ORIGIN, host=HOST, prefix='/api', stream=False):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
        conn.putrequest('POST' if data is not None else 'GET', prefix+'/'+path, skip_host=True)
        conn.putheader('Host', host)
        conn.putheader('X-Forwarded-For', '192.0.2.27')
        conn.putheader('X-Forwarded-Proto', 'https')
        if session:
            conn.putheader('Cookie', session['cookie'])
            conn.putheader('X-Hotel-Account', str(session['id']))
        if data is not None:
            payload = json.dumps(data).encode() if isinstance(data, dict) else data
            conn.putheader('Origin', origin)
            conn.putheader('Content-Type', 'application/json')
            conn.putheader('Content-Length', str(len(payload)))
            conn.putheader('X-Hotel-Client-Version', '0.20.0')
            conn.putheader('X-Hotel-Instance', instance)
        else:
            payload = None
        conn.endheaders(payload)
        response = conn.getresponse()
        if stream and response.status == 200:
            return conn,response
        try:
            return response.status, response.read(), response.headers
        finally:
            conn.close()

    def api(path, payload=None, session=None, expected=200, **kw):
        status, body, headers = request(path, payload, session, **kw)
        assert status == expected, (path, status, body[:200])
        return json.loads(body), headers

    def login(username, pin):
        data, headers = api('login', {'username': username, 'pin': pin})
        cookie = headers['Set-Cookie']
        assert 'Secure' in cookie and 'HttpOnly' in cookie and 'SameSite=Strict' in cookie
        return {'cookie': cookie.split(';')[0], 'id': data['user']['id']}

    def events(response, name):
        for _ in range(48):
            line = response.readline().decode().strip()
            if line == 'event: '+name:
                return json.loads(response.readline().decode()[6:])
            if not line and response.isclosed():
                break
        raise AssertionError('Missing '+name+' event')

    def write(session, endpoint, **fields):
        return api(endpoint, {'request_key': str(uuid.uuid4()), **fields}, session)[0]

    with server(env):
        health=api('health')[0]
        instance=health['install_id']
        assert all(health[k] for k in ('healthy','cashier_service_v2','sound_alerts_v1','online_sales_analysis_v1'))
        assert request('health', host='other.test.invalid')[0] == 400
        assert request('login', b'a'*25001)[0] == 413
        api('login', {'username':'manager','pin':PIN}, origin='https://other.test.invalid', expected=403)
        assert request('', prefix='')[0] == 200
        assert request('theme.js', prefix='')[0] == 200
        assert request('hotel.db', prefix='')[0] == 404
        manager = login('manager', PIN)
        assert api('me', session=manager)[0]['role'] == 'manager'
        print('PASS: normal startup, health/assets, host/origin checks, body limit and secure session cookie', flush=True)
        people={}
        for role in ('waiter','kitchen','cashier'):
            eid = write(manager, 'record-write', **{
                'path':'employees','data':{'name':'Test '+role, 'job':role,'joined':'2025-01-01','salary_paise':100000}})['id']
            api('access-manage', {'op':'create','employee_id':eid,'username':role+'.fixture','role':role,'pin':'51984376'},manager)
            old = login(role+'.fixture','51984376')
            api('auth-change-pin', {'current_pin':'51984376','new_pin':'63591842'},old)
            people[role]=login(role+'.fixture','63591842')
        waiter,kitchen,cashier = (people[k] for k in ('waiter','kitchen','cashier'))
        api('staff', session=cashier, expected=403)
        api('sales-live', session=cashier, expected=403)
        meal=write(manager,'record-write',**{'path':'menu','data':{'name':'Fixture Meal','category':'Test','price_paise':10000}})
        item=meal['id']
        connection, live = request('service-live',session=kitchen,stream=True)
        sales_conn, sales = request('sales-live?days=7',session=manager,stream=True)
        try:
            assert not events(live,'service')['tickets']
            assert events(sales,'sales')['total_paise']==0
            draft={'request_key':str(uuid.uuid4()),'table':1,'guest_count':2,'expected_visit_id':None,
                   'items':[{'id':item,'qty':2,'note':'Test','expected_unit_paise':10000}]}
            result=api('order',draft,waiter)[0]
            assert api('order',draft,waiter)[0]['ticket_id']==result['ticket_id']
            tid=result['ticket_id']
            assert any(t['id']==tid for t in events(live,'service')['tickets'])
            for status in ('preparing','ready'):
                api('status',{'ticket_id':tid,'status':status},kitchen)
            ready=next(t for t in api('service',session=waiter)[0]['tickets'] if t['id']==tid)
            assert ready['status']=='ready'
            write(waiter,'served',ticket_id=tid,ready_cycle=ready['ready_cycle'])
            bill=next(v for v in api('state',session=cashier)[0]['visits'] if v['id']==result['visit_id'])
            pay={'request_key':str(uuid.uuid4()),'visit_id':bill['id'],'table':1,'expected_revision':bill['revision'],
                 'expected_total_paise':20000,'payment':'Cash'}
            api('settle',pay,cashier)
            api('settle',pay,cashier)
            assert events(sales,'sales')['total_paise']==20000
            online=write(cashier,'online-action',action='create',channel='swiggy',external_id='FIXTURE-100',
                         customer_total=10000,items=[{'id':item,'qty':1,'price':10000,'note':''}],notes='')
            assert online['visit_id']
            analysis=events(sales,'sales')
            assert analysis['total_paise']==20000 and analysis['online_analysis']['order_value_paise']==10000
        finally:
            live.close()
            connection.close()
            sales.close()
            sales_conn.close()
        print('PASS: separate staff roles, real kitchen/Sales SSE, orders, serve, billing retries, Swiggy analysis', flush=True)
        assert shutil.which('rclone'), 'rclone required for transfer verification'
        remote=root/'test-remote'
        run(CODE/'backup_tool.py','worker',env={**env,'HOTEL_BACKUP_REMOTE':':local:'+str(remote)})
        status=api('backup-status',session=manager)[0]
        assert status['local']['ok'] and status['second_copy']['sync_verified']
        archive=next(remote.glob('*/hotel-*.hbackup'))
        assert len(list(remote.glob('*/*.happbackup')))==1
        restored=root/'restored'
        run(CODE/'server_admin.py','restore','--data',restored,'--archive',archive,'--key',key,'--port',port)
        with sqlite3.connect(restored/'hotel.db') as db:
            assert db.execute("SELECT SUM(total_paise) FROM visits WHERE status='closed' AND order_type='dine_in'").fetchone()[0]==20000
            assert db.execute('SELECT COUNT(*) FROM staff_sessions').fetchone()[0]==0
            query = "SELECT i.number, v.total_paise, v.payment, r.method, r.amount_paise FROM invoices i JOIN visits v ON v.id=i.visit_id JOIN bill_receipts r ON r.visit_id=i.visit_id ORDER BY i.number, r.method"
            with sqlite3.connect(data/'hotel.db') as original:
                expected = original.execute(query).fetchall()
            restored_bill = db.execute(query).fetchall()
            assert len(restored_bill) == 1 and restored_bill == expected
            assert restored_bill[0][1:] == (20000, 'Cash', 'Cash', 20000)
            print(f'PASS: matching invoice number, total and recorded payment {restored_bill[0]}', flush=True)
        print('PASS: live SQLite snapshot, encrypted archive, verified rclone transfer to separate test directory and detached restore',flush=True)

    with server(env):
        assert api('health')[0]['install_id']==instance
        assert api('sales?days=7',session=login('manager',PIN))[0]['total_paise']==20000
    with server({**env,'HOTEL_DATA_DIR':str(restored)}):
        restored_id=api('health')[0]['install_id']
        assert restored_id!=instance
        instance=restored_id
        assert api('sales?days=7',session=login('manager',PIN))[0]['total_paise']==20000
    print('PASS: process restart and restored copy both serve the expected bill totals',flush=True)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='restaurant-production-test-') as directory:
        main(Path(directory))
