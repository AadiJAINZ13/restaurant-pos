"""Actual QR staff/guest UI with Chromium viewport emulation and a local TLS proxy."""
from contextlib import closing
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from playwright.sync_api import sync_playwright

CODE = Path(__file__).resolve().parents[1] / 'app'
PIN = '48392751'


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        return sock.getsockname()[1]


def main(root):
    port, tls_port = free_port(), free_port()
    origin = f'https://localhost:{tls_port}'
    env = dict(os.environ, HOTEL_DATA_DIR=str(root/'data'), HOTEL_PUBLIC_ORIGIN=origin, HOTEL_PORT=str(port))
    subprocess.run([sys.executable,str(CODE/'server_admin.py'),'init','--data',str(root/'data')],input=PIN+'\n'+PIN+'\n',text=True,check=True,capture_output=True)
    log=(root/'server.log').open('w+')
    process=subprocess.Popen([sys.executable,str(CODE/'production_server.py')],cwd=CODE,env=env,stdout=log,stderr=log)
    for _ in range(80):
        try:
            with socket.create_connection(('127.0.0.1',port),timeout=.2):break
        except OSError:time.sleep(.1)
    class Proxy(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def handle_request(self):
            conn=http.client.HTTPConnection('127.0.0.1',port,timeout=20)
            body=self.rfile.read(int(self.headers.get('Content-Length',0)))
            headers={k:v for k,v in self.headers.items() if k.lower() not in ('connection','accept-encoding')}
            conn.request(self.command,self.path,body or None,headers)
            res=conn.getresponse()
            if 'text/event-stream' in res.getheader('Content-Type',''):
                self.send_response(res.status);self.send_header('Content-Type','text/event-stream');self.send_header('Connection','close');self.end_headers()
                try:
                    while chunk:=res.read1(4096):self.wfile.write(chunk);self.wfile.flush()
                except (BrokenPipeError,ConnectionResetError,http.client.IncompleteRead,OSError):pass
                finally:conn.close()
                return
            raw=res.read();self.send_response(res.status)
            for k,v in res.getheaders():
                if k.lower() not in ('transfer-encoding','connection','content-length'):self.send_header(k,v)
            self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw);conn.close()
        do_GET=handle_request
        do_POST=handle_request
    cert,key=root/'cert.pem',root/'key.pem'
    subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-keyout',str(key),'-out',str(cert),'-days','1','-subj','/CN=localhost'],check=True,capture_output=True)
    server=ThreadingHTTPServer(('127.0.0.1',tls_port),Proxy)
    ssl_context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);ssl_context.load_cert_chain(cert,key)
    server.socket=ssl_context.wrap_socket(server.socket,server_side=True)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True, executable_path=os.environ.get("CHROMIUM_PATH", "/usr/bin/chromium"), args=["--no-sandbox"])
            staff_context=browser.new_context(ignore_https_errors=True,viewport={'width':1366,'height':900})
            health=staff_context.request.get(origin+'/api/health').json()
            def api(path,payload=None):
                headers={'Origin':origin,'X-Hotel-Client-Version':health['version'],'X-Hotel-Instance':health['install_id']}
                if payload is not None:headers['X-Hotel-Account']=str(user['id']) if 'user' in locals() else str(manager_id[0])
                response=staff_context.request.post(origin+'/api/'+path,data=payload,headers=headers) if payload is not None else staff_context.request.get(origin+'/api/'+path)
                assert response.ok,(path,response.status,response.text()[:300])
                return response.json()
            manager_id=[0]
            response=staff_context.request.post(origin+'/api/login',data={'username':'manager','pin':PIN},headers={'Origin':origin,'X-Hotel-Client-Version':health['version'],'X-Hotel-Instance':health['install_id']})
            assert response.ok,response.text()
            manager_id[0]=response.json()['user']['id']
            with sqlite3.connect(root/'data/hotel.db') as db:
                for i in range(96):
                    db.execute('INSERT INTO menu(name,category,price_paise) VALUES(?,?,?)',(('Very long delicious vegetable preparation for menu wrapping '+str(i)) if i==0 else 'Dish '+str(i),['Starters','Main course','Breads','Drinks'][i%4],10000+i))
            fixture=os.environ.get('QR_MENU_FIXTURE')
            if fixture:
                real_menu=json.loads(Path(fixture).read_text())
                with sqlite3.connect(root/'data/hotel.db') as db:
                    db.execute('DELETE FROM menu WHERE id>1')
                    for item in real_menu['items']:
                        db.execute('INSERT INTO menu(name,category,price_paise,available) VALUES(?,?,?,?)',(item['name'],item['category'],item['price_paise'],item['available']))
                print('Testing with current public restaurant menu:',len(real_menu['items']),'items + one synthetic test dish',flush=True)
            anonymous=browser.new_context(ignore_https_errors=True)
            page=anonymous.new_page();page.goto(origin+'/qr-staff');page.get_by_role('heading',name='Staff sign-in required').wait_for();anonymous.close()
            staff=staff_context.new_page();errors=[];staff.on('pageerror',lambda e:errors.append(str(e)))
            staff.goto(origin+'/qr-staff');staff.get_by_role('button',name='Enable QR ordering',exact=True).wait_for()
            staff.on('dialog',lambda d:d.accept())
            staff.get_by_role('button',name='Enable QR ordering',exact=True).click();staff.locator('#confirmDecision').click()
            staff.get_by_role('heading',name='QR ordering is enabled').wait_for()
            staff.get_by_role('button',name='Register table',exact=True).click()
            staff.get_by_role('button',name='Start table session',exact=True).click()
            staff.locator('#guests').fill('2');staff.locator('#confirmDecision').click()
            staff.locator('.tablecode').wait_for()
            assert next(t for t in api('state')['floor_service'] if t['table_id']==1)['phase']=='seated'
            code=staff.locator('.tablecode').inner_text()
            guest_url=staff.get_by_role('link',name='Preview menu').get_attribute('href')
            image=staff_context.request.get(origin+'/api/qr-image?table=1')
            assert image.ok and '<svg' in image.text()
            guest_context=browser.new_context(ignore_https_errors=True,viewport={'width':390,'height':844},is_mobile=True,has_touch=True)
            guest=guest_context.new_page();guest.on('pageerror',lambda e:errors.append(str(e)));guest.on('console',lambda msg:print('GUEST CONSOLE',msg.text,flush=True) if msg.type=='error' else None);guest.goto(guest_url)
            guest.locator('#search').fill('Very long delicious');guest.get_by_role('button',name='Add dish',exact=True).click()
            guest.get_by_role('button',name='Review order',exact=True).click();guest.get_by_role('button',name='Close order review').click()
            assert len(guest.evaluate('cart'))==1
            guest.locator('#joinCode').fill('000000');guest.get_by_role('button',name='Join table',exact=True).click();guest.locator('#joinError').get_by_text('Table code is incorrect',exact=False).wait_for()
            guest.locator('#joinCode').fill(code);assert guest.locator('#joinCode').input_value()==code
            guest.get_by_role('button',name='Join table',exact=True).click()
            guest.wait_for_function('state?.ordering_open===true');guest.get_by_role('button',name='My orders',exact=False).click();guest.get_by_text('Ordering is open.',exact=False).wait_for(timeout=8000);guest.get_by_role('button',name='Menu',exact=True).click()
            assert len(guest.evaluate('cart'))==1, 'Joining must retain a pre-join cart'
            guest.locator('#search').fill('');guest.screenshot(path=str(root/'customer-menu.png'))
            staff.screenshot(path=str(root/'staff-active.png'))
            guest.evaluate('cart=[];save();paintCart()')
            for width,height in [(320,640),(360,740),(390,844),(430,932),(768,1024),(1366,900),(844,390)]:
                guest.set_viewport_size({'width':width,'height':height});staff.set_viewport_size({'width':width,'height':height})
                for page in (guest,staff):
                    page.wait_for_timeout(80)
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1'),('overflow',page.url,width)
                print(f'PASS: guest/staff layout {width}x{height}',flush=True)
            guest.set_viewport_size({'width':390,'height':844})
            guest.get_by_role('button',name='Menu',exact=True).click();guest.locator('#search').fill('Very long delicious')
            guest.get_by_role('button',name='Add dish',exact=True).first.click()
            guest.get_by_role('button',name='Review order',exact=True).click()
            guest.locator('[data-change="1"]').click();guest.locator('[data-note]').fill('No chilli <literal>')
            assert guest.locator('[data-note]').input_value()=='No chilli <literal>'
            guest.locator('[data-note]').focus();guest.wait_for_timeout(11000)
            assert guest.locator('[data-note]').input_value()=='No chilli <literal>'
            assert guest.locator('[data-note]').evaluate('(e)=>e===document.activeElement'), 'Polling stole note focus'
            guest.keyboard.press('Escape');guest.locator('#cartDialog').wait_for(state='hidden')
            guest.get_by_role('button',name='Review order',exact=True).click()
            guest.get_by_role('button',name='Close order review').click();guest.get_by_role('button',name='Review order',exact=True).click()
            for width,height in [(320,480),(390,844),(844,390)]:
                guest.set_viewport_size({'width':width,'height':height})
                bounds=guest.locator('#cartDialog').bounding_box();assert bounds['x']>=0 and bounds['y']>=0 and bounds['y']+bounds['height']<=height+1
                guest.locator('#submitOrder').scroll_into_view_if_needed()
                assert guest.locator('#submitOrder').is_visible()
            guest.set_viewport_size({'width':390,'height':844})
            # Simulate response loss AFTER the order is committed. Retry must retain its key.
            def drop_response(route):
                response=route.fetch()
                assert response.ok
                route.abort()
            guest.route('**/api/qr-public/order',drop_response,times=1)
            guest.get_by_role('button',name='Send to waiter',exact=True).click()
            guest.wait_for_timeout(500)
            guest.get_by_role('button',name='Retry same request',exact=True).wait_for()
            guest.get_by_role('button',name='Retry same request',exact=True).click()
            guest.locator('#cartDialog').wait_for(state='hidden')
            guest.get_by_text('Awaiting waiter',exact=True).wait_for()
            staff.get_by_role('button',name='Refresh',exact=True).click()
            staff.get_by_role('button',name='Accept & send to kitchen',exact=True).click()
            staff.locator('#confirmDecision').click()
            guest.get_by_text('Confirmed',exact=True).wait_for(timeout=12000)
            assert len(api('qr-staff')['requests'])==0
            state=api('state');visit=next(v for v in state['visits'] if v['table_no']==1)
            service=api('service');ticket=next(t for t in service['tickets'] if t['visit_id']==visit['id'])
            pos=staff_context.new_page();pos.on('pageerror',lambda e:errors.append(str(e)))
            pos.goto(origin+'/#kitchen')
            pos.locator('[data-next="preparing"]').first.wait_for(timeout=15000)
            pos.locator('[data-next="preparing"]').first.click()
            pos.locator('[data-ready-line]').first.wait_for();pos.locator('[data-ready-line]').first.click()
            pos.goto(origin+'/#service')
            pos.locator('[data-serve-line]').first.wait_for(timeout=15000);pos.locator('[data-serve-line]').first.click()
            guest.get_by_role('button',name='My orders',exact=False).click()
            guest.get_by_text('served',exact=True).wait_for(timeout=16000)
            guest.get_by_role('button',name='Request bill',exact=True).click()
            guest.get_by_role('button',name='Bill requested',exact=True).wait_for()
            visit=next(v for v in api('state')['visits'] if v['table_no']==1)
            pos.goto(origin+'/#billing');pos.locator('[data-settle]').first.wait_for(timeout=15000);pos.locator('[data-settle]').first.click()
            pos.locator('#closeModal').click();pos.locator('[data-settle]').first.click()
            pos.locator('#splitPaymentForm input[type="checkbox"][required]').check()
            pos.get_by_role('button',name='Save invoice & payments',exact=True).click()
            pos.locator('#splitPaymentForm').wait_for(state='hidden',timeout=15000)
            guest.get_by_role('button',name='Bill',exact=True).click();guest.get_by_role('heading',name='Final bill',exact=False).wait_for(timeout=16000)
            guest.get_by_text('Payment recorded',exact=True).wait_for()
            guest.screenshot(path=str(root/'guest-receipt.png'),full_page=True)
            staff.screenshot(path=str(root/'staff-phone.png'),full_page=True)
            pos.goto(origin+'/#tables');pos.locator('[data-open-qr]').wait_for(timeout=15000)
            pos.locator('#previewTablePhoto').click();pos.get_by_role('dialog').wait_for();pos.keyboard.press('Escape');pos.get_by_role('dialog').wait_for(state='hidden')
            pos.locator('[data-floor-action="depart"]').click();pos.locator('[data-floor-action="clean"]').wait_for();pos.locator('[data-floor-action="clean"]').click()
            staff.get_by_role('button',name='Refresh',exact=True).click();staff.get_by_role('button',name='Start table session',exact=True).wait_for();staff.get_by_role('button',name='Start table session',exact=True).click();staff.locator('#confirmDecision').click();staff.locator('.tablecode').wait_for()
            fresh_code=staff.locator('.tablecode').inner_text();assert fresh_code!=code
            # Old guest retains only their receipt. A second device joins an empty new party.
            newcomer=guest_context.new_page();newcomer.goto(guest_url);newcomer.locator('#joinCode').fill(fresh_code);newcomer.get_by_role('button',name='Join table',exact=True).click();newcomer.wait_for_function('state?.ordering_open===true');assert not newcomer.evaluate('state.tickets')
            print('PASS: main POS real UI kitchen preparation, dish ready, waiter pickup, payment, table navigation and modal Escape',flush=True)
            print('PASS: real UI customer-left, clean, new party session and previous-party receipt isolation',flush=True)
            pos.goto(origin+'/');pos.locator('.sidebar [data-route]').first.wait_for()
            routes_ui=pos.locator('.sidebar [data-route]').evaluate_all('(els)=>els.map(e=>e.dataset.route)')
            for name in routes_ui:
                pos.locator('.sidebar [data-route="'+name+'"]').click();pos.wait_for_timeout(200)
                assert pos.locator('#content').text_content().strip(),name
            for name,button in [('menu','#newItem'),('staff','#addEmployee'),('inventory','#newIngredient'),('bulk','#newBulk')]:
                target=pos.locator('.sidebar [data-route="'+name+'"]')
                if target.count():
                    target.click();pos.locator(button).wait_for();pos.locator(button).click();pos.locator('#modal .dialog').wait_for();pos.locator('#closeModal').click();pos.locator('#modal .dialog').wait_for(state='hidden')
            print('PASS: manager sidebar screens loaded:', ', '.join(routes_ui), '; menu/staff/inventory/party editor close controls',flush=True)

            assert not errors,errors
            print('PASS: real UI enable/register/start, QR image, guest join/cart/notes, response-loss retry, approval, bill request and final receipt',flush=True)
            browser.close()
    finally:
        server.shutdown();server.server_close();process.terminate();process.wait(timeout=10);log.close()


if __name__=='__main__':
    output=Path(sys.argv[1]) if len(sys.argv)>1 else Path(tempfile.mkdtemp(prefix='qr-browser-'))
    output.mkdir(exist_ok=True,parents=True)
    main(output)
