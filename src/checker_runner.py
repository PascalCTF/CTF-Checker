import importlib.util
import logging
import os
import re
import selectors
import signal
import site
import subprocess
import sys
import time
from datetime import datetime

from app import app, db
from models import Checker, CheckerExecution, ServerState
from time_utils import utcnow

CHECKER_TIMEOUT = 30
DEPENDENCY_TIMEOUT = 120
MAX_PROCESS_OUTPUT = 1024 * 1024
STORED_OUTPUT = 16 * 1024
IMPORT_PACKAGES = {'pwn': 'pwntools', 'PIL': 'Pillow', 'Crypto': 'pycryptodome', 'yaml': 'PyYAML', 'bs4': 'beautifulsoup4'}


def run_process(command, *, timeout, env=None, cwd=None):
    """Bound runtime and captured output, including subprocess descendants."""
    output = {'stdout': bytearray(), 'stderr': bytearray()}
    error = None
    deadline = time.monotonic() + timeout
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env=env, cwd=cwd, start_new_session=True) as process:
        try:
            with selectors.DefaultSelector() as streams:
                streams.register(process.stdout, selectors.EVENT_READ, 'stdout')
                streams.register(process.stderr, selectors.EVENT_READ, 'stderr')
                while streams.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        error = f'Process timed out after {timeout} seconds'
                        break
                    for key, _ in streams.select(min(remaining, 0.1)):
                        chunk = os.read(key.fileobj.fileno(), 65536)
                        if not chunk:
                            streams.unregister(key.fileobj)
                            continue
                        available = MAX_PROCESS_OUTPUT - sum(map(len, output.values()))
                        output[key.data].extend(chunk[:available])
                        if len(chunk) > available:
                            error = 'Process exceeded the 1 MB output limit'
                            break
                    if error:
                        break
                if not error:
                    try:
                        process.wait(timeout=max(0.001, deadline - time.monotonic()))
                    except subprocess.TimeoutExpired:
                        error = f'Process timed out after {timeout} seconds'
        finally:
            # A script may leave children behind or keep its output pipes open.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        return subprocess.CompletedProcess(command, process.returncode,
            output['stdout'].decode('utf-8', errors='replace'),
            output['stderr'].decode('utf-8', errors='replace')), error


def run_checker(checker):
    started = time.monotonic()
    output, errors, flag_found, status = '', None, None, 'error'
    try:
        if not os.path.isfile(checker.script_path):
            raise FileNotFoundError('Checker script is missing. Upload a replacement on the checker page.')
        missing = [name for name in checker.get_dependencies()
                   if importlib.util.find_spec(name) is None]
        if missing:
            packages = [IMPORT_PACKAGES.get(name, name) for name in missing]
            result, error = run_process(
                [sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check', '--no-input', *packages],
                timeout=DEPENDENCY_TIMEOUT)
            if error or result.returncode:
                raise RuntimeError('Dependency installation failed: ' + (error or result.stderr[-STORED_OUTPUT:]))
            importlib.invalidate_caches()
            user_packages = site.getusersitepackages()
            if os.path.isdir(user_packages) and user_packages not in sys.path:
                sys.path.append(user_packages)
        env = os.environ.copy()
        env.update(checker.get_env_variables())
        # A bundle's relative imports and data files resolve next to its script.
        result, error = run_process([sys.executable, os.path.abspath(checker.script_path)],
            env=env, cwd=os.path.dirname(os.path.abspath(checker.script_path)), timeout=CHECKER_TIMEOUT)
        output = result.stdout
        errors = result.stderr or None
        if error:
            errors = error + ('\n' + errors if errors else '')
        else:
            status = 'failure'
            if result.returncode == 0 and checker.expected_flag in output:
                flag_found, status = checker.expected_flag, 'success'
            else:
                prefix = os.getenv('FLAG_PREFIX', os.getenv('FLAG_FORMAT', 'pascalCTF'))
                found = re.search(re.escape(prefix) + r'\{[^}]+\}', output)
                flag_found = found.group(0)[:255] if found else None
                if result.returncode and not errors:
                    errors = f'Checker exited with code {result.returncode}'
    except Exception as error:
        errors = str(error)
    return CheckerExecution(checker_id=checker.id, status=status,
        output=output[:STORED_OUTPUT] or None, error_message=errors[:STORED_OUTPUT] if errors else None,
        execution_time=time.monotonic() - started, flag_found=flag_found)


def run_all_active_checkers():
    """Commit each result independently, so one bad checker cannot stop a cycle."""
    with app.app_context():
        try:
            state = ServerState.query.filter_by(key='last_run_time').first()
            if state is None:
                state = ServerState(key='last_run_time')
                db.session.add(state)
            state.value = utcnow().isoformat()
            db.session.commit()
            checker_ids = [checker.id for checker in Checker.query.filter_by(is_active=True).all()]
            logging.info('Running %s active checkers', len(checker_ids))
            for checker_id in checker_ids:
                try:
                    checker = db.session.get(Checker, checker_id)
                    if checker is None or not checker.is_active:
                        continue
                    original = (checker.script_path, checker.expected_flag, checker.env_variables)
                    execution = run_checker(checker)
                    # Release the old read transaction and reload settings. An operator
                    # may have deleted or edited this checker during its execution.
                    db.session.rollback()
                    checker = db.session.get(Checker, checker_id)
                    if checker is None or not checker.is_active:
                        continue
                    if original != (checker.script_path, checker.expected_flag, checker.env_variables):
                        continue
                    checker.last_run = utcnow()
                    checker.last_status = execution.status
                    db.session.add(execution)
                    db.session.commit()
                    logging.info('Checker %s completed: %s', checker_id, execution.status)
                except Exception:
                    db.session.rollback()
                    logging.exception('Unable to store result for checker %s', checker_id)
            cleanup_old_executions()
        except Exception:
            db.session.rollback()
            logging.exception('Checker cycle failed')
        finally:
            db.session.remove()


def get_last_run_time():
    """Return the last time the checkers were run"""
    with app.app_context():
        last_run_time_state = ServerState.query.filter_by(key='last_run_time').first()
        if last_run_time_state and last_run_time_state.value:
            return datetime.fromisoformat(last_run_time_state.value)
        return None


def cleanup_old_executions():
    """Remove old execution records to prevent database bloat"""
    try:
        checkers = Checker.query.all()
        
        for checker in checkers:
            old_executions = CheckerExecution.query.filter_by(
                checker_id=checker.id
            ).order_by(CheckerExecution.executed_at.desc(), CheckerExecution.id.desc()).offset(100).all()
            
            for execution in old_executions:
                db.session.delete(execution)
        
        db.session.commit()
        
    except Exception as e:
        logging.error(f"Error cleaning up old executions: {e}")
        db.session.rollback()
