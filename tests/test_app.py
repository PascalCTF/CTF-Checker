"""Run with: .venv/bin/python -m unittest discover -s tests -v"""
import io
import json
import os
import re
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
_storage = tempfile.TemporaryDirectory()
os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['UPLOAD_FOLDER'] = _storage.name
os.environ['APPLICATION_ROOT'] = '/'
os.environ['TRUST_PROXY_HEADERS'] = '0'
from main import app
from app import db, PrefixMiddleware
from models import Checker, CheckerExecution
from routes import find_dependencies
from werkzeug.middleware.proxy_fix import ProxyFix


class AppTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, SECRET_KEY='test-secret')
        self.original_wsgi = app.wsgi_app
        self.client = app.test_client()
        with app.app_context():
            db.drop_all()
            db.create_all()

    def tearDown(self):
        app.wsgi_app = self.original_wsgi
        with app.app_context():
            db.session.remove()

    def token(self, client=None, prefix=''):
        response = (client or self.client).get(prefix + '/add_checker')
        return re.search(r'name="_csrf_token" value="([^"]+)"', response.text)[1]

    def add_checker(self, prefix=''):
        token = self.token(prefix=prefix)
        return self.client.post(prefix + '/add_checker', data={
            '_csrf_token': token, 'name': 'Web service', 'expected_flag': 'flag{test}',
            'env_key_0': 'TOKEN', 'env_value_0': 'private-value',
            'script_file': (io.BytesIO(b'print("example")'), 'checker.py'),
        })

    def test_root_is_dashboard_and_legacy_redirects(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Operations overview', response.text)
        self.assertEqual(self.client.get('/dashboard').location, '/')
        self.assertEqual(self.client.get('/health').status_code, 200)

    def test_configured_prefix_links_assets_forms_and_redirects(self):
        app.wsgi_app = PrefixMiddleware(self.original_wsgi, '/checkers')
        response = self.client.get('/checkers/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('href="/checkers/static/style.css"', response.text)
        self.assertIn('href="/checkers/add_checker"', response.text)
        self.assertIn('const appRoot = "/checkers/"', response.text)
        with self.client.get('/checkers/static/dashboard.js') as asset:
            self.assertEqual(asset.status_code, 200)
        self.assertEqual(self.client.get('/checkers/dashboard').location, '/checkers/')
        self.assertEqual(self.add_checker('/checkers').location, '/checkers/')
        self.assertEqual(self.client.get('/checkers/api/checker_status').status_code, 200)
        page = self.client.get('/checkers/checker_details/1')
        self.assertEqual(page.status_code, 200)
        self.assertIn('appUrl(`api/execution_details/', page.text)
        self.assertIn('action="/checkers/delete_checker/1"', self.client.get('/checkers/').text)

    def test_proxy_stripped_prefix(self):
        app.wsgi_app = ProxyFix(self.original_wsgi, x_prefix=1)
        headers = {'X-Forwarded-Prefix': '/checkers'}
        page = self.client.get('/', headers=headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn('const appRoot = "/checkers/"', page.text)
        self.assertIn('href="/checkers/static/style.css"', page.text)
        self.assertEqual(self.client.get('/dashboard', headers=headers).location, '/checkers/')

    def test_wsgi_script_name(self):
        page = self.client.get('/', environ_overrides={'SCRIPT_NAME': '/nested/checkers'})
        self.assertIn('href="/nested/checkers/static/style.css"', page.text)
        self.assertIn('const appRoot = "/nested/checkers/"', page.text)

    def test_status_latest_execution_and_no_environment_values(self):
        self.assertEqual(self.add_checker().status_code, 302)
        with app.app_context():
            db.session.add_all([
                CheckerExecution(checker_id=1, status='failure', output='old'),
                CheckerExecution(checker_id=1, status='success', output='latest'),
            ])
            db.session.commit()
        response = self.client.get('/api/checker_status')
        checker = response.json['checkers'][0]
        self.assertEqual(checker['recent_output'], 'latest')
        self.assertEqual(checker['env_keys'], ['TOKEN'])
        self.assertNotIn('private-value', response.text)
        self.assertIsNone(response.json['server_time'])
        self.assertIn('polled_at', response.json)

    def test_actions_require_post_and_csrf(self):
        self.add_checker()
        self.assertEqual(self.client.get('/delete_checker/1').status_code, 405)
        self.assertEqual(self.client.get('/toggle_checker/1').status_code, 405)
        self.assertEqual(self.client.post('/delete_checker/1').status_code, 400)
        token = self.token()
        self.assertEqual(self.client.post('/toggle_checker/1', data={'_csrf_token': token}).status_code, 302)
        with app.app_context():
            self.assertFalse(db.session.get(Checker, 1).is_active)
        self.assertEqual(self.client.post('/delete_checker/1', data={'_csrf_token': token}).status_code, 302)
        self.assertEqual(self.client.get('/api/checker_status').json['checkers'], [])

    def test_invalid_upload_does_not_create_checker(self):
        token = self.token()
        for script, name, flag in [(b'not valid python !', 'Name', 'flag'), (b'print(1)', '', 'flag')]:
            response = self.client.post('/add_checker', data={
                '_csrf_token': token, 'name': name, 'expected_flag': flag,
                'script_file': (io.BytesIO(script), 'checker.py')})
            self.assertEqual(response.status_code, 400)
        with app.app_context():
            self.assertEqual(Checker.query.count(), 0)

    def test_bulk_import_is_atomic(self):
        token = self.token()
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as bundle:
            bundle.writestr('one/metadata.json', json.dumps({'name': 'One', 'expected_flag': 'flag'}))
            bundle.writestr('one/check.py', 'print(1)')
            bundle.writestr('two/metadata.json', '{invalid')
            bundle.writestr('two/check.py', 'print(2)')
        archive.seek(0)
        response = self.client.post('/add_bulk_checkers', data={
            '_csrf_token': token, 'zip_file': (archive, 'bundle.zip')})
        self.assertEqual(response.status_code, 400)
        with app.app_context():
            self.assertEqual(Checker.query.count(), 0)

    def test_valid_bulk_import(self):
        token = self.token()
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as bundle:
            bundle.writestr('one/metadata.json', json.dumps({'name': 'One', 'expected_flag': 'flag'}))
            bundle.writestr('one/check.py', 'print(1)')
        archive.seek(0)
        response = self.client.post('/add_bulk_checkers', data={
            '_csrf_token': token, 'zip_file': (archive, 'bundle.zip')})
        self.assertEqual(response.status_code, 302)
        with app.app_context():
            self.assertEqual(Checker.query.count(), 1)

    def test_import_detection_does_not_execute_modules(self):
        self.assertEqual(find_dependencies('import os\nfrom json import loads\nimport nonexistent_ctf_test_module'), ['nonexistent_ctf_test_module'])


if __name__ == '__main__':
    unittest.main()
