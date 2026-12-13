import os
import uuid
import ast
import importlib.util
import sys
from datetime import datetime
import zipfile
import tempfile
import shutil
import secrets
import hmac
import json
from flask import render_template, request, redirect, url_for, flash, jsonify, session, abort
from werkzeug.utils import secure_filename
from app import app, db
from models import Checker, CheckerExecution
import logging
from checker_runner import get_last_run_time

def csrf_token():
    if '_csrf_token' not in session:
        session['_csrf_token'] = secrets.token_hex(32)
    return session['_csrf_token']

app.jinja_env.globals['csrf_token'] = csrf_token

@app.before_request
def protect_forms():
    if request.method == 'POST':
        expected = session.get('_csrf_token', '')
        supplied = request.form.get('_csrf_token', '')
        if not expected or not hmac.compare_digest(expected.encode('utf-8'), supplied.encode('utf-8')):
            abort(400, description='Form expired. Reload the page and try again.')


@app.route('/health')
def health():
    """Health check endpoint for Docker healthcheck"""
    try:
        db.session.execute(db.text('SELECT 1'))
        db.session.commit()
        return jsonify({'status': 'healthy', 'database': 'connected'}), 200
    except Exception as e:
        logging.error(f"Health check failed: {e}")
        db.session.rollback()
        return jsonify({'status': 'unhealthy', 'database': 'disconnected', 'error': 'Database unavailable'}), 503

def find_dependencies(script_content):
    """Inspect imports without importing or executing uploaded modules."""
    tree = ast.parse(script_content)
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            imports.add(node.module.split('.')[0])
    return sorted(name for name in imports if name not in sys.stdlib_module_names
                  and importlib.util.find_spec(name) is None)


@app.route('/dashboard')
def legacy_dashboard():
    return redirect(url_for('dashboard'), code=308)


@app.route('/', endpoint='index')
@app.route('/')
def dashboard():
    checkers = Checker.query.order_by(Checker.created_at.desc(), Checker.id.desc()).all()
    return render_template('dashboard.html', checkers=checkers)


@app.route('/add_bulk_checkers', methods=['GET', 'POST'])
def add_bulk_checkers():
    if request.method == 'POST':
        if 'zip_file' not in request.files:
            flash('No ZIP file uploaded.', 'error')
            return render_template('add_bulk_checkers.html')

        file = request.files['zip_file']
        if file.filename == '':
            flash('No ZIP file selected.', 'error')
            return render_template('add_bulk_checkers.html')

        if file and file.filename.lower().endswith('.zip'):
            saved_paths = []
            try:
                with tempfile.TemporaryDirectory(dir=app.config['UPLOAD_FOLDER']) as staging:
                    with zipfile.ZipFile(file) as archive:
                        members = archive.infolist()
                        if len(members) > 500 or sum(m.file_size for m in members) > 32 * 1024 * 1024:
                            raise ValueError('Archive exceeds 500 files or 32 MB expanded size.')
                        for member in members:
                            destination = os.path.realpath(os.path.join(staging, member.filename))
                            if os.path.commonpath([staging, destination]) != staging:
                                raise ValueError('Archive contains an invalid path.')
                        archive.extractall(staging)
                    added_count = 0
                    for folder, dirs, filenames in os.walk(staging):
                        dirs.sort()
                        if 'metadata.json' not in filenames:
                            continue
                        scripts = sorted(name for name in filenames if name.endswith('.py'))
                        if not scripts:
                            continue
                        with open(os.path.join(folder, 'metadata.json'), encoding='utf-8') as metadata_file:
                            metadata = json.load(metadata_file)
                        if not isinstance(metadata, dict):
                            raise ValueError('Metadata must be a JSON object.')
                        name = metadata.get('name')
                        flag = metadata.get('expected_flag')
                        env_vars = metadata.get('env_variables', {})
                        if not isinstance(name, str) or not name.strip() or len(name) > 100:
                            raise ValueError('Each checker needs a name of up to 100 characters.')
                        if not isinstance(flag, str) or not flag.strip() or len(flag) > 255:
                            raise ValueError('Each checker needs a flag of up to 255 characters.')
                        if not isinstance(env_vars, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in env_vars.items()):
                            raise ValueError('Environment variables must be a JSON object of strings.')
                        source = os.path.join(folder, scripts[0])
                        with open(source, encoding='utf-8-sig') as script:
                            dependencies = find_dependencies(script.read())
                        target = os.path.join(app.config['UPLOAD_FOLDER'], f'{uuid.uuid4().hex}.py')
                        shutil.copyfile(source, target)
                        saved_paths.append(target)
                        checker = Checker(name=name.strip(), expected_flag=flag, script_path=target)
                        checker.set_env_variables(env_vars)
                        checker.set_dependencies(dependencies)
                        db.session.add(checker)
                        added_count += 1
                    db.session.commit()
                flash(f'{added_count} checkers added successfully!' if added_count else 'No valid checkers found in the ZIP file.', 'success' if added_count else 'warning')
                return redirect(url_for('dashboard'))
            except (zipfile.BadZipFile, ValueError, UnicodeError, SyntaxError, RuntimeError, OSError):
                db.session.rollback()
                for path in saved_paths:
                    try:
                        os.remove(path)
                    except OSError:
                        logging.warning('Unable to remove staged script')
                flash('Unable to import archive. Check its format, paths, metadata and Python scripts (maximum 500 files / 32 MB expanded).', 'error')
                return render_template('add_bulk_checkers.html'), 400
        else:
            flash('Only ZIP (.zip) files are allowed.', 'error')

    return render_template('add_bulk_checkers.html')


@app.route('/add_checker', methods=['GET', 'POST'])
def add_checker():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        expected_flag = request.form.get('expected_flag', '').strip()
        if not name or len(name) > 100 or not expected_flag or len(expected_flag) > 255:
            flash('Enter a name (up to 100 characters) and an expected flag (up to 255 characters).', 'error')
            return render_template('add_checker.html'), 400
        
        env_vars = {}
        for key, value in request.form.items():
            if key.startswith('env_key_') and value.strip():
                index = key.replace('env_key_', '')
                env_value = request.form.get(f'env_value_{index}', '').strip()
                if env_value:
                    env_vars[value.strip()] = env_value
        
        if 'script_file' not in request.files:
            flash('No script file uploaded.', 'error')
            return render_template('add_checker.html')
        
        file = request.files['script_file']
        if file.filename == '':
            flash('No script file selected.', 'error')
            return render_template('add_checker.html')
        
        if file and file.filename.lower().endswith('.py'):
            filename = secure_filename(f"{uuid.uuid4()}.py")
            file_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
            try:
                script_content = file.read().decode('utf-8-sig')
                dependencies = find_dependencies(script_content)
            except (UnicodeDecodeError, SyntaxError, ValueError):
                flash('Upload a valid UTF-8 Python script.', 'error')
                return render_template('add_checker.html'), 400
            with open(file_path, 'w', encoding='utf-8') as script:
                script.write(script_content)
            
            checker = Checker(
                name=name,
                script_path=file_path,
                expected_flag=expected_flag
            )
            checker.set_env_variables(env_vars)
            checker.set_dependencies(dependencies)
            db.session.add(checker)
            db.session.commit()
            
            flash(f'Checker "{name}" added successfully!', 'success')
            return redirect(url_for('dashboard'))
        else:
            flash('Only Python (.py) files are allowed.', 'error')
    
    return render_template('add_checker.html')

@app.route('/toggle_checker/<int:checker_id>', methods=['POST'])
def toggle_checker(checker_id):
    checker = db.get_or_404(Checker, checker_id)
    checker.is_active = not checker.is_active
    db.session.commit()
    
    status = 'activated' if checker.is_active else 'deactivated'
    flash(f'Checker "{checker.name}" {status}.', 'info')
    return redirect(url_for('dashboard'))

@app.route('/delete_checker/<int:checker_id>', methods=['POST'])
def delete_checker(checker_id):
    checker = db.get_or_404(Checker, checker_id)
    
    try:
        if os.path.exists(checker.script_path):
            os.remove(checker.script_path)
    except Exception as e:
        logging.error(f"Error deleting script file: {e}")
    
    db.session.delete(checker)
    db.session.commit()
    
    flash(f'Checker "{checker.name}" deleted successfully.', 'success')
    return redirect(url_for('dashboard'))

@app.route('/api/checker_status')
def checker_status():
    """API endpoint to get real-time checker status"""
    # Rank execution IDs per checker so polling uses two queries, regardless of count.
    ranked = db.session.query(
        CheckerExecution.id.label('id'),
        db.func.row_number().over(
            partition_by=CheckerExecution.checker_id,
            order_by=(CheckerExecution.executed_at.desc(), CheckerExecution.id.desc())
        ).label('rank')
    ).subquery()
    latest = {execution.checker_id: execution for execution in
              CheckerExecution.query.join(ranked, CheckerExecution.id == ranked.c.id)
              .filter(ranked.c.rank == 1).all()}
    status_data = []
    for checker in Checker.query.order_by(Checker.created_at.desc(), Checker.id.desc()).all():
        recent_execution = latest.get(checker.id)
        status_data.append({
            'id': checker.id,
            'name': checker.name,
            'status': checker.last_status,
            'last_run': checker.last_run.isoformat() if checker.last_run else None,
            'is_active': checker.is_active,
            'recent_output': recent_execution.output if recent_execution else None,
            'error_message': recent_execution.error_message if recent_execution else None,
            'env_keys': list(checker.get_env_variables())
        })

    last_run_time = get_last_run_time()
    
    return jsonify({
        'checkers': status_data,
        'server_time': last_run_time.isoformat() if last_run_time else None,
        'polled_at': datetime.now().isoformat()
    })

@app.route('/checker_details/<int:checker_id>', methods=['GET', 'POST'])
def checker_details(checker_id):
    checker = db.get_or_404(Checker, checker_id)
    
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        flag = request.form.get('expected_flag', '').strip()
        if not name or len(name) > 100 or not flag or len(flag) > 255:
            flash('A name (up to 100 characters) and flag (up to 255 characters) are required.', 'error')
            return redirect(url_for('checker_details', checker_id=checker_id))
        checker.name = name
        checker.expected_flag = flag
        checker.is_active = 'is_active' in request.form
        
        env_vars = {}
        for key, value in request.form.items():
            if key.startswith('env_key_'):
                index = key.split('_')[-1]
                env_key = value.strip()
                env_value = request.form.get(f'env_value_{index}', '').strip()
                if env_key and env_value:
                    env_vars[env_key] = env_value
        
        checker.set_env_variables(env_vars)
        
        if 'script_file' in request.files and request.files['script_file'].filename:
            script_file = request.files['script_file']
            try:
                if not script_file.filename.lower().endswith('.py'):
                    raise ValueError('Expected a Python file')
                script_content = script_file.read().decode('utf-8-sig')
                dependencies = find_dependencies(script_content)
            except (UnicodeDecodeError, SyntaxError, ValueError):
                db.session.rollback()
                flash('Upload a valid UTF-8 Python script.', 'error')
                return redirect(url_for('checker_details', checker_id=checker_id))
            script_path = os.path.join(app.config['UPLOAD_FOLDER'], f"{uuid.uuid4().hex}.py")
            with open(script_path, 'w', encoding='utf-8') as script:
                script.write(script_content)
            old_path = checker.script_path
            checker.script_path = script_path
            checker.set_dependencies(dependencies)
            db.session.commit()
            try:
                os.remove(old_path)
            except OSError:
                logging.warning('Unable to remove previous script')

        db.session.commit()
        flash(f'Checker "{checker.name}" updated successfully.', 'success')
        return redirect(url_for('checker_details', checker_id=checker_id))
    
    # Get execution history
    executions = CheckerExecution.query.filter_by(
        checker_id=checker_id
    ).order_by(CheckerExecution.executed_at.desc()).limit(50).all()
    
    return render_template('checker_details.html', checker=checker, executions=executions)

@app.route('/api/execution_details/<int:execution_id>')
def execution_details_api(execution_id):
    """API endpoint for execution details"""
    execution = db.get_or_404(CheckerExecution, execution_id)
    
    return jsonify({
        'id': execution.id,
        'executed_at': execution.executed_at.isoformat(),
        'status': execution.status,
        'output': execution.output,
        'error_message': execution.error_message,
        'execution_time': execution.execution_time,
        'flag_found': execution.flag_found
    })

@app.errorhandler(404)
def not_found_error(error):
    return render_template('404.html'), 404

@app.errorhandler(500)
def internal_error(error):
    db.session.rollback()
    return render_template('500.html'), 500

@app.errorhandler(400)
def bad_request(error):
    return render_template('request_error.html', title='Unable to submit form', message=error.description), 400

@app.errorhandler(413)
def upload_too_large(error):
    return render_template('request_error.html', title='Upload too large', message='Choose a file smaller than 16 MB and try again.'), 413
