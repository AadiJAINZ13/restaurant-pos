"""R3 workflow test. Copies application code only; never opens the real hotel.db."""
import argparse
import http.client
import http.cookiejar
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid


def run(project):
    files = tuple(json.loads((project/"release.json").read_text(encoding="utf-8-sig"))["files"])
    if any(Path(n).name!=n or n.endswith(".db") for n in files):raise ValueError("Invalid release manifest")
    for name in files:
        if not (project/name).is_file():
            raise RuntimeError('Release file missing: '+name+'. Check this installation against its release manifest.')
    with tempfile.TemporaryDirectory(prefix='hotel-test-') as folder:
        root=Path(folder)
        for name in files:shutil.copy2(project/name,root/name)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        fixture=root/'test_server.py'
        fixture.write_text('''import app,socket
import billing
billing.DEFAULT.update(enabled=False,mode='off')
app.verify_frontend(app.ROOT);app.init()
class Handler(app.Handler):
    dropped=set()
    def send_json(self,data,status=200,cookie=None):
        if self.path in ('/api/order','/api/settle') and status==200 and ('ticket_id' in data or 'total_paise' in data) and self.path not in self.dropped:
            self.dropped.add(self.path);self.close_connection=True
            self.connection.shutdown(socket.SHUT_RDWR);self.connection.close();return
        super().send_json(data,status,cookie)
app.HotelServer(('127.0.0.1',app.PORT),Handler).serve_forever()
''',encoding='utf-8')
        env={**os.environ,'HOTEL_PORT':str(port),'HOTEL_MANAGER_PIN':'211874','PYTHONIOENCODING':'utf-8'}
        log=(root/'test-server.log').open('w+',encoding='utf-8')
        proc=subprocess.Popen([sys.executable,str(fixture)],cwd=root,env=env,stdout=log,stderr=log)
        base=f'http://127.0.0.1:{port}/api/'
        try:
            health=None
            for _ in range(150):
                try:
                    with urllib.request.urlopen(base+'health',timeout=1) as response:health=json.load(response)
                    break
                except OSError:
                    if proc.poll() is not None:break
                    time.sleep(.1)
            if not health or not health.get('healthy') or health.get('version')!='0.20.0':
                log.flush();log.seek(0)
                raise RuntimeError('R3 test server did not start. '+log.read()[-3000:])
            def client():return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            def api(c,path,data=None,expected=200):
                if data is not None and path in ('menu','employees','attendance','salary','salary-paid'):
                    data={'request_key':str(uuid.uuid4()),'path':path,'data':data};path='record-write'
                headers={'X-Hotel-Client-Version':'0.20.0','X-Hotel-Instance':health['install_id']}
                if getattr(c,'account_id',None):headers['X-Hotel-Account']=str(c.account_id)
                if data is not None:headers['Content-Type']='application/json'
                req=urllib.request.Request(base+path,json.dumps(data).encode() if data is not None else None,headers)
                try:
                    with c.open(req,timeout=15) as response:
                        if response.status!=expected:raise AssertionError(f'{path}: expected {expected}, got {response.status}')
                        out=json.load(response)
                        if isinstance(out.get('user'),dict):c.account_id=out['user']['id']
                        return out
                except urllib.error.HTTPError as error:
                    out=json.load(error)
                    if error.code!=expected:raise AssertionError(f'{path}: expected {expected}, got {error.code}: {out}')
                    return out
            def event(stream):
                for _ in range(35):
                    line=stream.readline().decode('utf-8').strip()
                    if line.startswith('data: '):
                        value=json.loads(line[6:])
                        if 'days' in value:return value
                raise AssertionError('Sales stream event missing')
            def write(c,path,data):return api(c,path,{**data,'request_key':str(uuid.uuid4())})
            def require(condition,message):
                if not condition:raise AssertionError(message)
            manager=client()
            api(manager,'login',{'username':'manager','pin':'211874'})
            api(manager,'state',expected=428)
            api(manager,'auth-change-pin',{'current_pin':'211874','new_pin':'27486195'})
            people={}
            for role in ('waiter','kitchen','cashier'):
                eid=api(manager,'employees',{'name':'Test '+role,'job':role,'joined':'2026-01-01','salary_paise':1000000})['id']
                api(manager,'access-manage',{'op':'create','employee_id':eid,'username':role+'.test','role':role,'pin':'58274916'})
                c=client();api(c,'login',{'username':role+'.test','pin':'58274916'})
                api(c,'auth-change-pin',{'current_pin':'58274916','new_pin':'49628375'})
                people[role]=c
            waiter,kitchen,cashier=(people[r] for r in ('waiter','kitchen','cashier'))
            print('PASS 1/9 - Temporary manager, waiter, kitchen and cashier accounts created.',flush=True)
            api(manager,'menu',{'name':'Terminal Test Meal','category':'Test','price_paise':10000})
            item=next(m for m in api(manager,'state')['menu'] if m['name']=='Terminal Test Meal')
            ingredient=write(manager,'inventory-ingredient',{'name':'Test Paneer','category':'Test','unit':'kg','minimum':'0.1','opening':'1'})['id']
            write(manager,'recipe-save',{'item_id':item['id'],'version':0,'enabled':True,'note':'Test only','components':[{'ingredient_id':ingredient,'quantity':'150','unit':'g'}]})
            order={'table':1,'expected_visit_id':None,'guest_count':2,'request_key':str(uuid.uuid4()),'items':[{'id':item['id'],'qty':2,'note':'Test only','expected_unit_paise':10000}]}
            try:
                api(waiter,'order',order)
                raise AssertionError('Expected deliberate lost order response')
            except (http.client.RemoteDisconnected,ConnectionResetError):pass
            require(api(waiter,'operation?key='+order['request_key'])['status']=='completed','Order was not durably saved')
            result=api(waiter,'order',order);tid=result['ticket_id']
            visit=next(v for v in api(manager,'state')['visits'] if v['id']==result['visit_id'])
            require(len(visit['tickets'])==1 and visit['total_paise']==20000,'Order duplicated or wrong total')
            print('PASS 2/9 - Table 1: 2 meals x Rs 100 = Rs 200; lost-response retry created one ticket.',flush=True)
            ticket=next(t for t in api(kitchen,'service')['tickets'] if t['id']==tid)
            require(ticket['lines'][0]['qty']==2,'Kitchen quantity is wrong')
            api(kitchen,'status',{'ticket_id':tid,'status':'preparing'})
            stock=lambda:next(i['on_hand_base'] for i in api(manager,'inventory')['ingredients'] if i['id']==ingredient)
            require(stock()==700,'Expected 700g after using 300g')
            api(kitchen,'status',{'ticket_id':tid,'status':'preparing'},409)
            require(stock()==700,'Stock deducted twice')
            print('PASS 3/9 - Kitchen preparation used 300g; repeated start did not deduct stock twice.',flush=True)
            api(kitchen,'status',{'ticket_id':tid,'status':'ready'})
            ready=next(t for t in api(waiter,'service')['tickets'] if t['id']==tid)
            require(ready['status']=='ready','Waiter did not receive ready state')
            # Validate the actual event stream data; this does not test browser sound/UI.
            with waiter.open(base+'service-live',timeout=5) as stream:
                event_data=None
                for _ in range(25):
                    line=stream.readline().decode('utf-8').strip()
                    if line.startswith('data: '):event_data=json.loads(line[6:]);break
                require(event_data and any(t['id']==tid and t['status']=='ready' for t in event_data.get('tickets',[])),'Ready event missing from live stream')
            print('PASS 4/9 - Waiter ready queue and live service event contain the ticket.',flush=True)
            write(waiter,'served',{'ticket_id':tid,'ready_cycle':ready['ready_cycle']})
            require(next(t for t in api(waiter,'service')['tickets'] if t['id']==tid)['status']=='served','Served status missing')
            print('PASS 5/9 - Waiter handover changed the ticket to Served.',flush=True)
            bill=next(v for v in api(cashier,'state')['visits'] if v['id']==result['visit_id'])
            live=manager.open(base+'sales-live?days=30',timeout=8)
            require(event(live)['total_paise']==0,'Sales stream baseline is wrong')
            pay={'visit_id':bill['id'],'table':1,'expected_revision':bill['revision'],'expected_total_paise':20000,'payment':'Cash','request_key':str(uuid.uuid4())}
            try:
                api(cashier,'settle',pay)
                raise AssertionError('Expected deliberate lost payment response')
            except (http.client.RemoteDisconnected,ConnectionResetError):pass
            api(cashier,'settle',pay);api(cashier,'settle',pay)
            try:
                change=event(live)
                require(change['total_paise']==20000 and len(change['days'])==30,'Open filtered sales stream did not update after payment')
            finally:live.close()
            current=api(manager,'state')
            for phase,action in [('seated','depart'),('cleaning','clean')]:
                floor=next(t for t in api(waiter,'state')['floor_service'] if t['table_id']==1)
                require(floor['phase']==phase,'Unexpected physical table phase')
                write(waiter,'floor-action',{'action':action,'table_id':1,'expected_visit_id':bill['id'],'expected_revision':floor['revision']})
            require(next(t for t in api(waiter,'state')['floor_service'] if t['table_id']==1)['phase']=='available','Table did not become available after cleaning')
            require(len(current['history'])==1 and current['history'][0]['total_paise']==20000,'Payment duplicated or wrong amount')
            print('PASS 6/9 - Cashier recorded Rs 200 once; Table 1 is free.',flush=True)
            sales=api(manager,'sales')
            require(sales['total_paise']==20000 and sales['bills']==1 and len(sales['days'])==7,'Seven-day sales are incorrect')
            with manager.open(base+'sales-live',timeout=5) as stream:
                event_data=None
                for _ in range(25):
                    line=stream.readline().decode('utf-8').strip()
                    if line.startswith('data: '):event_data=json.loads(line[6:]);break
                require(event_data and event_data.get('total_paise')==20000,'Live sales event has wrong amount')
            for n in (1,30,90,366):
                filtered=api(manager,'sales?days='+str(n))
                require(len(filtered['days'])==n and filtered['total_paise']==20000,'Sales day filter failed')
                require(filtered['top_items_quantity'][0]['quantity']==2,'Top-dish quantity is wrong')
            day=sales['server_today'];month=day[:7]
            exact=api(manager,'sales?start='+day+'&end='+day+'&month='+month)
            require(len(exact['days'])==1 and exact['month_analysis']['month']==month,'Custom date/month filter failed')
            for query in ('days=0','days=367','start=2026-01-01','month=invalid'):
                api(manager,'sales?'+query,expected=400)
                api(manager,'sales-live?'+query,expected=400)
            for image in ('login-restaurant.png','menu-foods.png','menu-foods-extra.png'):
                with manager.open(base.replace('/api/','/')+image,timeout=5) as response:
                    require(response.headers.get_content_type()=='image/png' and response.read(8)==b'\x89PNG\r\n\x1a\n','Local image route failed')
            require('server_now' in api(waiter,'service'),'Service clock is missing')
            print('PASS 7/9 - Sales ranges, top dishes, month selection, live payment update and three local images verified.',flush=True)
            for area in ('staff','access','sales','recipes'):api(waiter,area,expected=403)
            api(waiter,'menu',{'name':'Blocked','category':'Test','price_paise':100},403)
            print('PASS 8/9 - Waiter cannot open salaries, login management, sales or edit menu.',flush=True)
            activity=api(manager,'access')['activity']
            orders=[a for a in activity if a['action']=='order']
            payments=[a for a in activity if a['action']=='settle']
            require(len(orders)==len(payments)==1,'Duplicate original-action audit')
            require(orders[0]['actor_id']==waiter.account_id and payments[0]['actor_id']==cashier.account_id,'Wrong actor in activity')
            print('PASS 9/9 - Activity identifies waiter/cashier; retries did not duplicate the original actions.',flush=True)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:proc.wait(timeout=10)
                except subprocess.TimeoutExpired:proc.kill();proc.wait(timeout=10)
            log.close()
    print('\nALL 9 CHECKS PASSED. Temporary data removed. Real hotel data was not opened or changed.')
    print('These are server/API checks. Browser layout, sound and another device still need a live check.')

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project',type=Path,default=Path(__file__).resolve().parent)
    args=parser.parse_args()
    try:run(args.project.expanduser().resolve())
    except Exception as error:
        print('\nTEST FAILED:',error,file=sys.stderr)
        sys.exit(1)
