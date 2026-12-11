"""Serve the POS through Uvicorn. The HTTP server is bound to loopback."""
import asyncio
from contextlib import closing
from datetime import datetime, timezone
from email.message import Message
from functools import partial
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
from urllib.parse import parse_qs, urlsplit

import uvicorn


def load_application():
    data = Path(os.environ['HOTEL_DATA_DIR']).resolve()
    code = Path(__file__).resolve().parent
    if data == code or code in data.parents or data in code.parents:
        raise RuntimeError('Use a data directory separate from the application files.')
    if not (data / 'hotel.db').is_file() or not (data / 'hotel-settings.json').is_file():
        raise RuntimeError('Initialize or restore the restaurant using server_admin.py before starting.')
    if (data / 'DEMO-MODE.json').exists():
        raise RuntimeError('Choose a live database or initialize a fresh restaurant.')
    if not os.environ.get('HOTEL_PUBLIC_ORIGIN'):
        raise RuntimeError('Set HOTEL_PUBLIC_ORIGIN to the exact HTTPS address.')
    os.environ['HOTEL_SUPERVISED'] = '1'
    import app
    app.verify_frontend(code)
    with closing(app.connect()) as db:
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise RuntimeError('Database check failed before startup.')
    app.init()
    return app


class Request:
    """Small request/response interface used by the existing POS handler methods."""

    def __init__(self, handler, scope, body):
        self.command = scope['method']
        path = scope.get('raw_path', scope['path'].encode()).decode('ascii')
        query = scope.get('query_string', b'').decode('ascii')
        if not path.startswith('/') or path.startswith('//'):
            raise ValueError('Invalid path')
        self.path = path + ('?' + query if query else '')
        self.client_address = scope.get('client') or ('unknown', 0)
        self.headers = Message()
        for key, value in scope['headers']:
            self.headers[key.decode('ascii')] = value.decode('latin-1')
        self.rfile, self.wfile = BytesIO(body), BytesIO()
        self.status, self.response_headers = 500, []
        self.close_connection = False
        self.handler = handler

    def __getattr__(self, name):
        return getattr(self.handler, name).__get__(self, type(self))

    def send_response(self, status):
        self.status = int(status)
        self.response_headers = []

    def send_header(self, key, value):
        if key.lower() != 'connection':
            self.response_headers.append((key.lower().encode('ascii'), value.encode('latin-1')))

    def end_headers(self):
        pass


class Production:
    def __init__(self, pos):
        self.pos = pos
        self.host = urlsplit(pos.PUBLIC_ORIGIN).netloc
        self.database_slots = asyncio.Semaphore(16)
        self.live_connections = 0

    async def run_sync(self, fn):
        async with self.database_slots:
            return await asyncio.to_thread(fn)

    async def json_error(self, send, status, message):
        body = json.dumps({'error': message}).encode()
        await send({'type': 'http.response.start', 'status': status,
                    'headers': [(b'content-type', b'application/json'), (b'cache-control', b'no-store')]})
        await send({'type': 'http.response.body', 'body': body})

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return
        method = scope['method']
        hosts = [v.decode('latin-1').lower() for n, v in scope['headers'] if n == b'host']
        if hosts != [self.host]:
            return await self.json_error(send, 400, 'Use the configured restaurant address.')
        if method not in ('GET', 'POST'):
            return await self.json_error(send, 405, 'Use GET or POST.')
        body = bytearray()

        async def read_body():
            while True:
                entry = await receive()
                if entry['type'] == 'http.disconnect':
                    return None
                body.extend(entry.get('body', b''))
                if len(body) > 25000:
                    return False
                if not entry.get('more_body'):
                    return True

        try:
            complete = await asyncio.wait_for(read_body(), 15)
        except TimeoutError:
            return await self.json_error(send, 408, 'Request body timed out.')
        if complete is None:
            return
        if complete is False:
            return await self.json_error(send, 413, 'Request body is too large.')
        try:
            request = Request(self.pos.Handler, scope, body)
        except ValueError:
            return await self.json_error(send, 400, 'Invalid URL encoding.')
        if method == 'POST':
            del request.headers['Content-Length']
            request.headers['Content-Length'] = str(len(body))
        path = urlsplit(request.path).path
        if method == 'GET' and path in ('/api/service-live', '/api/sales-live'):
            return await self.stream(request, path, receive, send)
        # Monitoring receives a minimal public response. POS pages still use /api/health.
        if method == 'GET' and path == '/readyz':
            try:
                await self.run_sync(self.check_database)
            except sqlite3.Error:
                return await self.json_error(send, 503, 'Database unavailable.')
            await send({'type': 'http.response.start', 'status': 200,
                        'headers': [(b'content-type', b'text/plain'), (b'cache-control', b'no-store')]})
            return await send({'type': 'http.response.body', 'body': b'ok\n'})
        await self.run_sync(request.do_GET if method == 'GET' else request.do_POST)
        await send({'type': 'http.response.start', 'status': request.status, 'headers': request.response_headers})
        await send({'type': 'http.response.body', 'body': request.wfile.getvalue()})

    def check_database(self):
        with closing(self.pos.connect()) as db:
            db.execute('SELECT 1 FROM staff_accounts LIMIT 1').fetchone()

    def live_frame(self, request, service, params):
        request.require(*(('manager', 'waiter', 'kitchen') if service else ('manager',)))
        with closing(self.pos.connect()) as db:
            if service:
                return {**self.pos.service_state(db), 'install_id': self.pos.SETTINGS['install_id']}
            return self.pos.sales_snapshot(db, params=params)

    async def stream(self, request, path, receive, send):
        if self.live_connections >= 40:
            return await self.json_error(send, 503, 'Live connections busy. The app will retry.')
        self.live_connections += 1
        service = path == '/api/service-live'
        event = 'service' if service else 'sales'
        params = parse_qs(urlsplit(request.path).query)
        frame = partial(self.live_frame, request, service, params)
        disconnected = None
        try:
            try:
                payload = await self.run_sync(frame)
            except self.pos.ApiError as err:
                return await self.json_error(send, err.status, err.message)
            except ValueError as err:
                return await self.json_error(send, 400, str(err))
            except sqlite3.Error:
                return await self.json_error(send, 503, 'Live data temporarily unavailable.')
            await send({'type': 'http.response.start', 'status': 200, 'headers': [
                (b'content-type', b'text/event-stream; charset=utf-8'),
                (b'cache-control', b'no-cache, no-store'), (b'x-accel-buffering', b'no')]})
            await send({'type': 'http.response.body', 'body': b'retry: 2000\n\n', 'more_body': True})
            disconnected = asyncio.create_task(receive())
            previous, age = None, 0
            while not disconnected.done():
                raw = json.dumps(payload, ensure_ascii=False)
                if raw != previous:
                    stamp = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
                    payload['server_now' if service else 'updated_at'] = stamp
                    body = f'event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n'.encode()
                    previous, age = raw, 0
                    await send({'type': 'http.response.body', 'body': body, 'more_body': True})
                elif age >= 3:
                    await send({'type': 'http.response.body', 'body': b'event: heartbeat\ndata: {}\n\n', 'more_body': True})
                    age = 0
                done, _ = await asyncio.wait({disconnected}, timeout=1)
                if done:
                    break
                age += 1
                try:
                    payload = await self.run_sync(frame)
                except (self.pos.ApiError, sqlite3.Error, ValueError):
                    break
            if not disconnected.done():
                await send({'type': 'http.response.body', 'body': b''})
        finally:
            self.live_connections -= 1
            if disconnected and not disconnected.done():
                disconnected.cancel()


if __name__ == '__main__':
    pos = load_application()
    uvicorn.run(Production(pos), host='127.0.0.1', port=pos.PORT, http='h11', ws='none',
                lifespan='off', proxy_headers=True, forwarded_allow_ips='127.0.0.1',
                limit_concurrency=96, timeout_keep_alive=5, timeout_graceful_shutdown=5,
                h11_max_incomplete_event_size=16384, access_log=False, server_header=False)
