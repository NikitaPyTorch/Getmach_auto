from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from urllib.parse import parse_qs, urlsplit


@contextmanager
def serve_demo(offers):
    applied = set()
    profile = {
        'id': 'demo-candidate', 'first_name': 'Анна', 'last_name': 'Примерова',
        'salary_expectations_currency': 'RUB', 'salary_expectations_from': 120000,
        'location_id': 'demo-city', 'citizenships': [], 'work_permits': [],
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_json(self, status, data):
            body = json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == '/api/offers':
                self.send_json(200, {'offers': offers, 'meta': {'offset': 0, 'limit': 20,
                                                               'total': len(offers)}})
            elif url.path == '/api/auth/me':
                vacancy = parse_qs(url.query).get('vacancy_id', [''])[0]
                self.send_json(200, {**profile, 'already_applied': vacancy == '101' and 101 in applied})
            elif url.path == '/api/profiles':
                self.send_json(200, profile)
            else:
                self.send_json(404, {'error': 'unknown route'})

        def do_POST(self):
            if self.path != '/api/offers/101/apply':
                self.send_json(404, {'error': 'unknown vacancy'})
                return
            if 101 in applied:
                self.send_json(409, {'error': 'duplicate'})
                return
            body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            mime = f'Content-Type: {self.headers.get("Content-Type", "")}\r\n\r\n'.encode('ascii')
            form = BytesParser(policy=policy.default).parsebytes(mime + body)
            fields = {part.get_param('name', header='content-disposition'):
                      part.get_payload(decode=True).decode('utf-8') for part in form.iter_parts()}
            if ('FastAPI' not in fields.get('cover_letter', '') or
                    fields.get('first_name') != profile['first_name']):
                self.send_json(400, {'error': 'missing letter or wrong profile'})
                return
            applied.add(101)
            self.send_json(200, {'application_id': 'demo-application-101'})

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', applied
        finally:
            server.shutdown()
            thread.join()
