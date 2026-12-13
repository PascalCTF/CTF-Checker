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
from urllib.parse import urljoin, urlsplit
from unittest.mock import patch
from html.parser import HTMLParser

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
_storage = tempfile.TemporaryDirectory()
os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['UPLOAD_FOLDER'] = _storage.name
os.environ['APPLICATION_ROOT'] = '/'
os.environ['TRUST_PROXY_HEADERS'] = '0'
from main import app
from app import db, PrefixMiddleware
from models import Checker, CheckerExecution, ServerState
from checker_runner import run_checker, run_all_active_checkers, run_process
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
        self.assertEqual(urljoin('http://host/dashboard', self.client.get('/dashboard').location), 'http://host/')
        self.assertEqual(self.client.get('/health').status_code, 200)

    def test_configured_prefix_links_assets_forms_and_redirects(self):
        app.wsgi_app = PrefixMiddleware(self.original_wsgi, '/checkers')
        response = self.client.get('/checkers/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('href="./static/style.css"', response.text)
        self.assertIn('href="./add_checker"', response.text)
        self.assertIn('const appRoot = new URL("./", window.location.href).pathname', response.text)
        with self.client.get('/checkers/static/dashboard.js') as asset:
            self.assertEqual(asset.status_code, 200)
        self.assertEqual(urljoin('/checkers/dashboard', self.client.get('/checkers/dashboard').location), '/checkers/')
        self.assertEqual(urljoin('/checkers/add_checker', self.add_checker('/checkers').location), '/checkers/')
        self.assertEqual(self.client.get('/checkers/api/checker_status').status_code, 200)
        page = self.client.get('/checkers/checker_details/1')
        self.assertEqual(page.status_code, 200)
        self.assertIn('appUrl(`api/execution_details/', page.text)
        self.assertIn('action="./delete_checker/1"', self.client.get('/checkers/').text)

    def test_proxy_stripped_prefix(self):
        app.wsgi_app = ProxyFix(self.original_wsgi, x_prefix=1)
        headers = {'X-Forwarded-Prefix': '/checkers'}
        page = self.client.get('/', headers=headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn('const appRoot = new URL("./", window.location.href).pathname', page.text)
        self.assertIn('href="./static/style.css"', page.text)
        self.assertEqual(urljoin('/checkers/dashboard', self.client.get('/dashboard', headers=headers).location), '/checkers/')

    def test_wsgi_script_name(self):
        page = self.client.get('/', environ_overrides={'SCRIPT_NAME': '/nested/checkers'})
        self.assertIn('href="./static/style.css"', page.text)
        self.assertIn('const appRoot = new URL("./", window.location.href).pathname', page.text)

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

    def test_stripped_mount_needs_no_configuration_for_entire_navigation(self):
        class Links(HTMLParser):
            def __init__(self):
                super().__init__()
                self.urls = []
            def handle_starttag(self, tag, attrs):
                for name, value in attrs:
                    if name in ('href', 'src', 'action') and value and not value.startswith(('#', 'https://')):
                        self.urls.append(value)

        self.add_checker()
        for mount in ('', '/checkers', '/nested/checkers'):
            with self.subTest(mount=mount):
                for path in ('/', '/add_checker', '/add_bulk_checkers', '/checker_details/1', '/missing/nested/page'):
                    page = self.client.get(path)
                    links = Links()
                    links.feed(page.text)
                    self.assertGreater(len(links.urls), 4)
                    for link in links.urls:
                        public = urljoin('https://host' + mount + path, link)
                        self.assertTrue(urlsplit(public).path.startswith(mount + '/'), public)
                        internal = urlsplit(public).path[len(mount):]
                        if '/static/' in internal or internal in ('/', '/add_checker', '/add_bulk_checkers', '/checker_details/1'):
                            with self.client.get(internal) as result:
                                self.assertEqual(result.status_code, 200, public)
                for path in ('/dashboard', '/toggle_checker/1'):
                    response = self.client.get(path) if path == '/dashboard' else self.client.post(path, data={'_csrf_token': self.token()})
                    self.assertEqual(urljoin(mount + path, response.location), mount + '/')
                response = self.client.post('/checker_details/1', data={
                    '_csrf_token': self.token(), 'name': 'Edited', 'expected_flag': 'flag{test}', 'is_active': 'on'})
                self.assertEqual(urljoin(mount + '/checker_details/1', response.location), mount + '/checker_details/1')

    def test_form_errors_preserve_input_and_environment_values(self):
        response = self.client.post('/add_checker', data={
            '_csrf_token': self.token(), 'name': 'Keep this name', 'expected_flag': 'flag{test}',
            'env_key_0': 'SECRET', 'env_value_0': '  intentional whitespace  ',
            'script_file': (io.BytesIO(b'invalid ! python'), 'checker.py')})
        self.assertEqual(response.status_code, 400)
        self.assertIn('value="Keep this name"', response.text)
        self.assertIn('value="  intentional whitespace  "', response.text)
        self.add_checker()
        response = self.client.post('/checker_details/1', data={
            '_csrf_token': self.token(), 'name': 'Edited name', 'expected_flag': '', 'is_active': 'on'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('value="Edited name"', response.text)
        self.assertIn('id="edit-form" method="POST" enctype="multipart/form-data" style="display: block;"', response.text)
        with app.app_context():
            self.assertEqual(db.session.get(Checker, 1).name, 'Web service')

    def test_environment_empty_values_and_whitespace_round_trip(self):
        response = self.client.post('/add_checker', data={
            '_csrf_token': self.token(), 'name': 'Env', 'expected_flag': 'flag',
            'env_key_0': 'EMPTY', 'env_value_0': '', 'env_key_1': 'PADDED', 'env_value_1': ' value ',
            'script_file': (io.BytesIO(b'print(1)'), 'checker.py')})
        self.assertEqual(response.status_code, 302)
        with app.app_context():
            self.assertEqual(db.session.get(Checker, 1).get_env_variables(), {'EMPTY': '', 'PADDED': ' value '})

    def test_invalid_or_duplicate_environment_names_fail_before_save(self):
        for keys in [('BAD=NAME', 'OTHER'), ('SAME', 'SAME')]:
            response = self.client.post('/add_checker', data={
                '_csrf_token': self.token(), 'name': 'Env', 'expected_flag': 'flag',
                'env_key_0': keys[0], 'env_value_0': 'x', 'env_key_1': keys[1], 'env_value_1': 'y',
                'script_file': (io.BytesIO(b'print(1)'), 'checker.py')})
            self.assertEqual(response.status_code, 400)
        with app.app_context():
            self.assertEqual(Checker.query.count(), 0)

    def archive(self, files):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as bundle:
            for path, content in files.items():
                bundle.writestr(path, content)
        archive.seek(0)
        return self.client.post('/add_bulk_checkers', data={
            '_csrf_token': self.token(), 'zip_file': (archive, 'bundle.zip')})

    def test_bulk_bundle_preserves_helpers_and_data_and_can_be_replaced(self):
        response = self.archive({
            'demo/metadata.json': json.dumps({'name': 'Bundle', 'expected_flag': 'flag{test}'}),
            'demo/checker.py': 'from helper import flag\nprint(flag())',
            'demo/helper.py': 'def flag():\n    return open("flag.txt").read()',
            'demo/flag.txt': 'flag{test}'})
        self.assertEqual(response.status_code, 302)
        with app.app_context():
            checker = db.session.get(Checker, 1)
            original = Path(checker.script_path).parent
            self.assertEqual(checker.get_dependencies(), [])
            self.assertEqual(run_checker(checker).status, 'success')
        response = self.client.post('/checker_details/1', data={
            '_csrf_token': self.token(), 'name': 'Bundle', 'expected_flag': 'flag{test}', 'is_active': 'on',
            'script_file': (io.BytesIO(b'from helper import flag\nprint(flag())'), 'new.py')})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(original.exists())
        with app.app_context():
            checker = db.session.get(Checker, 1)
            replacement = Path(checker.script_path).parent
            self.assertTrue((replacement / 'flag.txt').exists())
            self.assertEqual(run_checker(checker).status, 'success')
        self.client.post('/delete_checker/1', data={'_csrf_token': self.token()})
        self.assertFalse(replacement.exists())

    def test_empty_ambiguous_and_invalid_archives_do_not_commit(self):
        metadata = json.dumps({'name': 'Bundle', 'expected_flag': 'flag'})
        for files in ({'readme.txt': 'Nothing here'},
                      {'demo/metadata.json': metadata},
                      {'demo/metadata.json': metadata, 'demo/a.py': '', 'demo/b.py': ''},
                      {'../outside.py': '', 'demo/metadata.json': metadata, 'demo/check.py': ''}):
            before = set(Path(_storage.name).iterdir())
            self.assertEqual(self.archive(files).status_code, 400)
            self.assertEqual(set(Path(_storage.name).iterdir()), before)
        with app.app_context():
            self.assertEqual(Checker.query.count(), 0)

    def test_failed_database_commit_removes_new_upload(self):
        token = self.token()
        before = set(Path(_storage.name).iterdir())
        from sqlalchemy.exc import SQLAlchemyError
        with patch.object(db.session, 'commit', side_effect=SQLAlchemyError('Unavailable')):
            response = self.client.post('/add_checker', data={
                '_csrf_token': token, 'name': 'Name', 'expected_flag': 'flag',
                'script_file': (io.BytesIO(b'print(1)'), 'checker.py')})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(set(Path(_storage.name).iterdir()), before)
        with app.app_context():
            self.assertEqual(Checker.query.count(), 0)

    def test_scheduler_records_missing_scripts_and_initializes_heartbeat(self):
        self.add_checker()
        with app.app_context():
            Path(db.session.get(Checker, 1).script_path).unlink()
        run_all_active_checkers()
        with app.app_context():
            checker = db.session.get(Checker, 1)
            self.assertEqual(checker.last_status, 'error')
            self.assertIn('missing', CheckerExecution.query.one().error_message)
            self.assertIsNotNone(ServerState.query.filter_by(key='last_run_time').one().value)

    def test_scheduler_skips_inactive_and_keeps_other_results(self):
        self.add_checker()
        self.add_checker()
        with app.app_context():
            db.session.get(Checker, 1).is_active = False
            db.session.commit()
        run_all_active_checkers()
        with app.app_context():
            self.assertEqual(db.session.get(Checker, 1).last_status, 'pending')
            self.assertEqual(db.session.get(Checker, 2).last_status, 'failure')
            self.assertEqual(CheckerExecution.query.count(), 1)

    def test_flag_matching_is_case_sensitive_and_nonzero_exit_fails(self):
        self.add_checker()
        with app.app_context():
            checker = db.session.get(Checker, 1)
            for source, expected in [('print("flag{TEST}")', 'failure'),
                                     ('print("flag{test}"); raise SystemExit(1)', 'failure'),
                                     ('print("flag{test}")', 'success')]:
                Path(checker.script_path).write_text(source)
                self.assertEqual(run_checker(checker).status, expected)

    def test_process_timeout_and_output_limit_are_bounded(self):
        result, error = run_process([sys.executable, '-u', '-c', 'import time; print("partial"); time.sleep(10)'], timeout=0.15)
        self.assertIn('timed out', error)
        self.assertIn('partial', result.stdout)
        result, error = run_process([sys.executable, '-c', 'print("x" * (2 * 1024 * 1024))'], timeout=3)
        self.assertIn('output limit', error)
        self.assertLessEqual(len(result.stdout), 1024 * 1024)

    def test_api_errors_are_json_and_responses_do_not_cache_forms(self):
        response = self.client.get('/api/execution_details/999')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json, {'error': 'Not found'})
        self.assertEqual(self.client.get('/').headers['Cache-Control'], 'no-store')
        self.assertRegex(self.client.get('/api/checker_status').json['polled_at'], r'\+00:00$')

    def test_scheduler_starts_immediately_and_does_not_duplicate_jobs(self):
        import threading
        import scheduler
        called = threading.Event()
        try:
            with patch.object(scheduler, 'run_all_active_checkers', side_effect=called.set):
                scheduler.start_scheduler()
                original = scheduler.scheduler
                scheduler.start_scheduler()
                self.assertIs(scheduler.scheduler, original)
                self.assertTrue(called.wait(2))
                job = original.get_job('checker_execution')
                self.assertTrue(job.coalesce)
                self.assertEqual(job.max_instances, 1)
        finally:
            scheduler.stop_scheduler()

    def test_old_session_cookie_does_not_interfere_with_checker_forms(self):
        self.client.set_cookie('session', 'ctfd-cookie')
        token = self.token()
        response = self.client.post('/add_checker', data={
            '_csrf_token': token, 'name': 'Cookie test', 'expected_flag': 'flag',
            'script_file': (io.BytesIO(b'print(1)'), 'checker.py')})
        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(self.client.get_cookie('ctf_checker_session'))
        self.assertEqual(self.client.get_cookie('session').value, 'ctfd-cookie')


if __name__ == '__main__':
    unittest.main()
