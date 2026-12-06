import argparse
import json
import os
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from select import select
from tempfile import TemporaryDirectory
from threading import Event, Lock

from follow.http import make_follow_handler
from publish.http import make_hall_handler
from rehearsal_demo import Client, publish_pair, running
from score.initialize import initialize_rehearsal


LOOPBACK = '127.0.0.1'


class Service:
    def __init__(self, role, database, environment, port=0):
        self.role = role
        self.database = database
        self.environment = environment
        self.requested_port = port
        self.process = None
        self.port = None

    def start(self):
        if self.process is not None:
            raise RuntimeError('Service already started')
        self.process = subprocess.Popen([
            sys.executable, '-B', '-m', 'meeting_lab', self.role,
            '--db', str(self.database), '--port', str(self.requested_port),
        ], env=self.environment, stdout=subprocess.PIPE, text=True)
        try:
            ready, _, _ = select([self.process.stdout], [], [], 12)
            line = self.process.stdout.readline().strip() if ready else ''
            if not line.startswith('LISTENING '):
                raise RuntimeError(f'{self.role} did not report readiness: {line!r}')
            self.port = int(line.split()[1])
        except BaseException:
            self.stop()
            raise

    @property
    def client(self):
        if self.port is None:
            raise RuntimeError('Service is stopped')
        return Client(self.port)

    def stop(self):
        process = self.process
        self.process = None
        self.port = None
        if process is None:
            return
        try:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=4)
        finally:
            process.stdout.close()


class Interruption:
    def __init__(self, phase, drop, path, repeat):
        self.phase = phase
        self.drop = drop
        self.path = path
        self.repeat = repeat
        self.reached = Event()
        self.release = Event()

    def pause(self):
        self.reached.set()
        return self.release.wait(12) and not self.drop


class Relay:
    def __init__(self):
        self.service = None
        self.next_gate = None
        self.lock = Lock()

    @contextmanager
    def interrupt(self, phase='response', *, drop=False, path=None, repeat=False):
        if phase not in ('request', 'response'):
            raise ValueError('Expected request or response')
        gate = Interruption(phase, drop, path, repeat)
        with self.lock:
            if self.next_gate is not None:
                raise RuntimeError('An interruption is already armed')
            self.next_gate = gate
        try:
            yield gate
        finally:
            with self.lock:
                if self.next_gate is gate:
                    self.next_gate = None
            gate.release.set()

    def take_gate(self, path):
        with self.lock:
            gate = self.next_gate
            if gate is not None and gate.path in (None, path):
                if not gate.repeat:
                    self.next_gate = None
                return gate
        return None

    def handler(self):
        relay = self
        hop_headers = {'connection', 'content-length', 'host', 'keep-alive',
                       'proxy-connection', 'te', 'trailer', 'transfer-encoding', 'upgrade'}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def forward(self):
                self.close_connection = True
                gate = relay.take_gate(self.path)
                if gate and gate.phase == 'request' and not gate.pause():
                    return
                port = relay.service.port if relay.service else None
                if port is None:
                    self.send_error(502, 'Desk unavailable')
                    return
                self.connection.settimeout(10)
                headers = {k: v for k, v in self.headers.items() if k.lower() not in hop_headers}
                length = int(self.headers.get('Content-Length', '0'))
                body = self.rfile.read(length) if length else (b'' if self.command == 'POST' else None)
                connection = HTTPConnection(LOOPBACK, port, timeout=10)
                try:
                    connection.request(self.command, self.path, body, headers)
                    response = connection.getresponse()
                    content = response.read()
                    status = response.status
                    headers = response.getheaders()
                except (OSError, HTTPException):
                    self.send_error(502, 'Desk unavailable')
                    return
                finally:
                    connection.close()
                if gate and gate.phase == 'response' and not gate.pause():
                    return
                self.send_response(status)
                for key, value in headers:
                    if key.lower() not in hop_headers | {'server', 'date'}:
                        self.send_header(key, value)
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                try:
                    self.wfile.write(content)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_GET = forward
            do_POST = forward

        return Handler


class Lab:
    def __init__(self, directory, stack, hall_port=0):
        self.relays = {desk: Relay() for desk in ('A', 'B')}
        self.links = {desk: stack.enter_context(running(relay.handler()))
                      for desk, relay in self.relays.items()}
        registry = {desk: f'http://{LOOPBACK}:{link.port}' for desk, link in self.links.items()}
        environment = {**os.environ, 'REHEARSAL_DESK_URLS': json.dumps(registry)}
        environment.pop('REHEARSAL_DESK_ID', None)
        self.hall = Service('hall', directory / 'hall.sqlite3', environment)
        self.desks = {desk: Service('desk', directory / f'{desk}.sqlite3',
                                    {**environment, 'REHEARSAL_DESK_ID': desk})
                      for desk in self.relays}
        initial = initialize_rehearsal(self.hall.database)['added'][0]
        self.scope = {key: initial[key] for key in ('scene', 'curtain')}
        for desk, service in self.desks.items():
            self.relays[desk].service = service
        for service in (self.hall, *self.desks.values()):
            stack.callback(service.stop)
            service.start()
        self.proof, pieces = publish_pair(self.hall.client, initial, 'meeting-lab', page_size=1)
        for service in self.desks.values():
            for payload in pieces.values():
                service.client.ok('/intake', {'scene': self.scope['scene'], 'payload': payload})
        self.open('S')
        if hall_port:
            self.hall.stop()
            self.hall.requested_port = hall_port
            self.hall.start()

    def open(self, session):
        for service in self.desks.values():
            first = service.client.ok('/open', {**self.scope, 'session_id': session})
            expect(first['status'], 'open')
            expect(first['page'], 1)

    def page(self, desk, number, status=200, session='S'):
        received, result = self.desks[desk].client.call('/page', {'session_id': session, 'page': number})
        expect(received, status)
        if status == 200:
            expect(result['page'], number)
        return result


def expect(actual, expected):
    if actual != expected:
        raise AssertionError(f'Expected {expected!r}, got {actual!r}')


def smoke(lab):
    desk = lab.desks['B']
    opening = lab.links['B'].ok('/receipts/' + lab.scope['scene'] + '/' + lab.scope['curtain'])
    expect(len(opening['receipts']), 2)
    with lab.relays['B'].interrupt(drop=True) as gate:
        gate.release.set()
        try:
            lab.links['B'].ok('/receipts/' + lab.scope['scene'] + '/' + lab.scope['curtain'])
        except HTTPException:
            expect(gate.reached.is_set(), True)
        else:
            raise AssertionError('Relay did not lose a response')
    original = lab.page('B', 2)
    desk.stop()
    desk.start()
    expect(lab.page('B', 2), original)
    for number in (3, 4, 5):
        lab.page('B', number)
    closed = desk.client.ok('/close', {'session_id': 'S', 'request_id': 'smoke-close'})
    expect(closed['status'], 'closed')
    expect([item['page'] for item in closed['pages']], [1, 2, 3, 4, 5])
    expect(lab.page('A', 2)['sources']['left']['proof_id'], lab.proof['proof_id'])
    print(json.dumps({'proof_id': lab.proof['proof_id'], 'ordinary_closure': closed}, ensure_ascii=False))


def exercise(lab):
    hall = lab.hall.client
    other = lab.desks['B']
    request = {'meeting_id': 'join-1', 'proof_id': lab.proof['proof_id'],
               'sessions': {'A': 'S', 'B': 'S'}, 'candidates': [2, 4]}
    lab.page('B', 2)
    lab.page('B', 3)
    first = lab.page('A', 1)
    other.stop()
    status, pending = hall.call('/meetings', request)
    expect(status, 202)
    expect(pending['status'], 'pending')
    expect(hall.ok('/meetings/join-1')['status'], 'pending')
    expect(lab.page('A', 1), first)
    other.start()
    with lab.relays['B'].interrupt(drop=True) as gate:
        gate.release.set()
        status, result = hall.call('/meetings', request)
        expect(gate.reached.is_set(), True)
    if status == 202:
        result = hall.ok('/meetings', request)
    else:
        expect(status, 200)
    expect(result, {'meeting_id': 'join-1', 'status': 'confirmed', 'proof_id': lab.proof['proof_id'],
                    'sessions': request['sessions'], 'page': 4})
    expect(hall.ok('/meetings/join-1'), result)
    expect(hall.ok('/meetings', request), result)
    expect(hall.call('/meetings', {**request, 'candidates': [4]})[0], 409)
    lab.open('other')
    exhausted = {**request, 'meeting_id': 'none', 'sessions': {'A': 'other', 'B': 'other'}}
    for desk in ('A', 'B'):
        for number in (2, 3, 4):
            lab.page(desk, number, session='other')
    expect(hall.call('/meetings', exhausted)[0], 409)
    for desk in ('A', 'B'):
        lab.page(desk, 5, session='other')
    lab.hall.stop()
    lab.page('A', 2)
    lab.page('A', 3)
    at_meeting = lab.page('A', 4)
    expect(at_meeting['meeting_id'], 'join-1')
    expect(lab.page('A', 4), at_meeting)
    lab.page('A', 5, 202)
    close = {'session_id': 'S', 'request_id': 'meeting-close'}
    incomplete = lab.desks['A'].client.ok('/close', close)
    expect(incomplete, {'status': 'incomplete', 'missing': {'left': [5], 'right': [5]}})
    expect(lab.page('B', 4)['meeting_id'], 'join-1')
    other.stop()
    other.start()
    lab.page('A', 5)
    closed = lab.desks['A'].client.ok('/close', close)
    expect(closed['status'], 'closed')
    expect([item['page'] for item in closed['pages']], [1, 2, 3, 4, 5])
    expect(lab.desks['A'].client.ok(f"/closures/{closed['closure_id']}"), closed)
    print(json.dumps({'meeting': result, 'before_peer_arrival': incomplete, 'closure': closed}, ensure_ascii=False))


def race(lab):
    hall = lab.hall.client
    request = {'meeting_id': 'race-1', 'proof_id': lab.proof['proof_id'],
               'sessions': {'A': 'S', 'B': 'S'}, 'candidates': [2, 4]}
    with ThreadPoolExecutor(max_workers=1) as pool:
        with lab.relays['B'].interrupt('request', repeat=True) as gate:
            attempt = pool.submit(hall.call, '/meetings', request)
            expect(gate.reached.wait(8), True)
            first_at_b = lab.page('B', 2)
            gate.release.set()
        status, result = attempt.result()
    if status == 202:
        result = hall.ok('/meetings', request)
    else:
        expect(status, 200)
    expect(result['page'], 4)
    expect(lab.page('B', 2), first_at_b)
    print(json.dumps({'meeting': result, 'earlier_receipt': first_at_b}, ensure_ascii=False))


def stop_on_signal(signum, frame):
    raise SystemExit(0)


def main():
    parser = argparse.ArgumentParser(description='Run the rehearsal HTTP sample and lab.')
    parser.add_argument('mode', choices=('serve', 'smoke', 'exercise', 'race', 'hall', 'desk'))
    parser.add_argument('--db', type=Path)
    parser.add_argument('--host', choices=(LOOPBACK,), default=LOOPBACK)
    parser.add_argument('--port', type=int, default=0)
    args = parser.parse_args()
    if args.mode in ('hall', 'desk'):
        if args.db is None:
            parser.error('--db is required for hall or desk')
        factory = make_hall_handler if args.mode == 'hall' else make_follow_handler
        with ThreadingHTTPServer((args.host, args.port), factory(args.db)) as server:
            print(f'LISTENING {server.server_port}', flush=True)
            server.serve_forever()
        return
    signal.signal(signal.SIGTERM, stop_on_signal)
    with TemporaryDirectory() as working, ExitStack() as stack:
        lab = Lab(Path(working), stack, hall_port=args.port)
        if args.mode == 'serve':
            print(json.dumps({'hall_port': lab.hall.port, 'registry': {name: link.port for name, link in lab.links.items()},
                              'proof_id': lab.proof['proof_id']}), flush=True)
            if lab.hall.process.wait() != 0:
                raise RuntimeError('Hall exited unexpectedly')
        elif args.mode == 'smoke':
            smoke(lab)
        elif args.mode == 'exercise':
            exercise(lab)
        else:
            race(lab)


if __name__ == '__main__':
    main()
