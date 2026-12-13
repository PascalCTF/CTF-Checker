import os
import uuid
from time_utils import utcnow, isoformat_utc
import zipfile
import tempfile
import shutil
import secrets
import hmac
import json
from flask import render_template, request, redirect, flash, jsonify, session, abort
from urls import url_for
from sqlalchemy.exc import SQLAlchemyError
from uploads import (find_dependencies, validate_fields, parse_environment,
                     environment_rows, remove_script)
from app import app, db
from models import Checker, CheckerExecution
import logging
from checker_runner import get_last_run_time

def csrf_token():
    if '_csrf_token' not in session:
        session['_csrf_token'] = secrets.token_hex(32)
    return session['_csrf_token']

app.jinja_env.globals['csrf_token'] = csrf_token

def form_environment(checker=None):
    if request.method == 'POST':
        return environment_rows(request.form) or [('', '')]
    return list(checker.get_env_variables().items()) if checker and checker.get_env_variables() else [('', '')]

app.jinja_env.globals['form_environment'] = form_environment

@app.after_request
def prevent_stale_pages(response):
    if request.endpoint != 'static':
        response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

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
            return render_template('add_bulk_checkers.html'), 400

        file = request.files['zip_file']
        if file.filename == '':
            flash('No ZIP file selected.', 'error')
            return render_template('add_bulk_checkers.html'), 400

        if file and file.filename.lower().endswith('.zip'):
            saved_paths = []
            try:
                with tempfile.TemporaryDirectory(dir=app.config['UPLOAD_FOLDER']) as staging:
                    with zipfile.ZipFile(file) as archive:
                        members = archive.infolist()
                        if len(members) > 500 or sum(m.file_size for m in members) > 32 * 1024 * 1024:
                            raise ValueError('Archive exceeds 500 files or 32 MB expanded size.')
                        for member in members:
                            if '\\' in member.filename or member.filename.startswith('/') or '..' in member.filename.split('/'):
                                raise ValueError('Archive paths must stay inside the ZIP directory.')
                            if (member.external_attr >> 16) & 0o170000 == 0o120000:
                                raise ValueError('Archive cannot contain symbolic links.')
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
                        with open(os.path.join(folder, 'metadata.json'), encoding='utf-8') as metadata_file:
                            metadata = json.load(metadata_file)
                        if not isinstance(metadata, dict):
                            raise ValueError('Metadata must be a JSON object.')
                        name = metadata.get('name')
                        flag = metadata.get('expected_flag')
                        env_vars = metadata.get('env_variables', {})
                        name, flag, env_vars = validate_fields(name, flag, env_vars)
                        entry = metadata.get('script')
                        if entry is None:
                            entry = next((candidate for candidate in ('checker.py', 'check.py') if candidate in scripts), None)
                            if entry is None and len(scripts) == 1:
                                entry = scripts[0]
                        if not isinstance(entry, str) or entry not in scripts:
                            raise ValueError('Each checker needs a Python entry point. Use checker.py, check.py, or set "script" in metadata.json.')
                        source = os.path.join(folder, entry)
                        with open(source, encoding='utf-8-sig') as script:
                            dependencies = find_dependencies(script.read())
                        local_modules = {item[:-3] for item in scripts} | {
                            item for item in dirs if os.path.isfile(os.path.join(folder, item, '__init__.py'))}
                        dependencies = [item for item in dependencies if item not in local_modules]
                        bundle_path = os.path.join(app.config['UPLOAD_FOLDER'], uuid.uuid4().hex)
                        target = os.path.join(bundle_path, entry)
                        saved_paths.append(target)
                        shutil.copytree(folder, bundle_path)
                        checker = Checker(name=name, expected_flag=flag, script_path=target)
                        checker.set_env_variables(env_vars)
                        checker.set_dependencies(dependencies)
                        db.session.add(checker)
                        added_count += 1
                    if not added_count:
                        raise ValueError('No checker metadata.json files were found in the ZIP archive.')
                    db.session.commit()
                flash(f'{added_count} checkers added successfully!', 'success')
                return redirect(url_for('dashboard'))
            except (zipfile.BadZipFile, ValueError, UnicodeError, SyntaxError, RuntimeError, OSError, SQLAlchemyError) as error:
                db.session.rollback()
                for path in saved_paths:
                    try:
                        remove_script(path, app.config['UPLOAD_FOLDER'])
                    except OSError:
                        logging.warning('Unable to remove staged script')
                logging.warning('Bulk import failed: %s', error)
                if isinstance(error, (OSError, SQLAlchemyError)):
                    flash('Unable to save imported checkers. Please try again.', 'error')
                    return render_template('add_bulk_checkers.html'), 500
                flash(str(error) if isinstance(error, ValueError) else 'Unable to import archive. Check its metadata and Python scripts (maximum 500 files / 32 MB expanded).', 'error')
                return render_template('add_bulk_checkers.html'), 400
        else:
            flash('Only ZIP (.zip) files are allowed.', 'error')
            return render_template('add_bulk_checkers.html'), 400

    return render_template('add_bulk_checkers.html')


@app.route('/add_checker', methods=['GET', 'POST'])
def add_checker():
    if request.method == 'POST':
        try:
            name, expected_flag, env_vars = validate_fields(
                request.form.get('name'), request.form.get('expected_flag'),
                parse_environment(request.form))
        except ValueError as error:
            flash(str(error), 'error')
            return render_template('add_checker.html'), 400
        
        if 'script_file' not in request.files:
            flash('No script file uploaded.', 'error')
            return render_template('add_checker.html'), 400
        
        file = request.files['script_file']
        if file.filename == '':
            flash('No script file selected.', 'error')
            return render_template('add_checker.html'), 400
        
        if file and file.filename.lower().endswith('.py'):
            filename = f"{uuid.uuid4().hex}.py"
            file_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
            try:
                script_content = file.read().decode('utf-8-sig')
                dependencies = find_dependencies(script_content)
            except (UnicodeDecodeError, SyntaxError, ValueError):
                flash('Upload a valid UTF-8 Python script.', 'error')
                return render_template('add_checker.html'), 400
            try:
                with open(file_path, 'w', encoding='utf-8') as script:
                    script.write(script_content)
                checker = Checker(name=name, script_path=file_path, expected_flag=expected_flag)
                checker.set_env_variables(env_vars)
                checker.set_dependencies(dependencies)
                db.session.add(checker)
                db.session.commit()
            except (OSError, SQLAlchemyError):
                db.session.rollback()
                try:
                    remove_script(file_path, app.config['UPLOAD_FOLDER'])
                except OSError:
                    logging.exception('Unable to clean up failed upload')
                logging.exception('Unable to save checker')
                flash('Unable to save checker. Please try again.', 'error')
                return render_template('add_checker.html'), 500
            
            flash(f'Checker "{name}" added successfully!', 'success')
            return redirect(url_for('dashboard'))
        else:
            flash('Only Python (.py) files are allowed.', 'error')
            return render_template('add_checker.html'), 400
    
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
    path, name = checker.script_path, checker.name
    db.session.delete(checker)
    db.session.commit()
    try:
        remove_script(path, app.config['UPLOAD_FOLDER'])
    except OSError as e:
        logging.error(f"Error deleting script file: {e}")
    flash(f'Checker "{name}" deleted successfully.', 'success')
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
            'last_run': isoformat_utc(checker.last_run),
            'is_active': checker.is_active,
            'recent_output': recent_execution.output if recent_execution else None,
            'error_message': recent_execution.error_message if recent_execution else None,
            'env_keys': list(checker.get_env_variables())
        })

    last_run_time = get_last_run_time()
    
    return jsonify({
        'checkers': status_data,
        'server_time': isoformat_utc(last_run_time),
        'polled_at': isoformat_utc(utcnow())
    })

@app.route('/checker_details/<int:checker_id>', methods=['GET', 'POST'])
def checker_details(checker_id):
    checker = db.get_or_404(Checker, checker_id)
    def page(status=200):
        executions = CheckerExecution.query.filter_by(checker_id=checker_id).order_by(
            CheckerExecution.executed_at.desc(), CheckerExecution.id.desc()).limit(50).all()
        return render_template('checker_details.html', checker=checker, executions=executions), status
    
    if request.method == 'POST':
        replacement = None
        old_path = checker.script_path
        try:
            name, flag, env_vars = validate_fields(
                request.form.get('name'), request.form.get('expected_flag'),
                parse_environment(request.form))
            script_file = request.files.get('script_file')
            if script_file and script_file.filename:
                if not script_file.filename.lower().endswith('.py'):
                    raise ValueError('Upload a Python (.py) file.')
                script_content = script_file.read().decode('utf-8-sig')
                dependencies = find_dependencies(script_content)
                # Imported bundles keep their helper files when replacing the entry point.
                bundle = os.path.join(app.config['UPLOAD_FOLDER'], uuid.uuid4().hex)
                replacement = os.path.join(bundle, os.path.basename(old_path))
                if os.path.dirname(old_path) != app.config['UPLOAD_FOLDER']:
                    shutil.copytree(os.path.dirname(old_path), bundle)
                else:
                    os.makedirs(bundle)
                with open(replacement, 'w', encoding='utf-8') as script:
                    script.write(script_content)
                local_modules = {item[:-3] for item in os.listdir(bundle) if item.endswith('.py')} | {
                    item for item in os.listdir(bundle) if os.path.isdir(os.path.join(bundle, item))}
                checker.script_path = replacement
                checker.set_dependencies([item for item in dependencies if item not in local_modules])
            checker.name = name
            checker.expected_flag = flag
            checker.is_active = 'is_active' in request.form
            checker.set_env_variables(env_vars)
            db.session.commit()
        except (ValueError, SyntaxError, UnicodeError, OSError, SQLAlchemyError) as error:
            db.session.rollback()
            if replacement:
                try:
                    remove_script(replacement, app.config['UPLOAD_FOLDER'])
                except OSError:
                    logging.exception('Unable to remove failed replacement')
            if isinstance(error, (ValueError, SyntaxError, UnicodeError)):
                flash(str(error) if isinstance(error, ValueError) and not isinstance(error, UnicodeError)
                      else 'Upload a valid UTF-8 Python script.', 'error')
                return page(400)
            logging.exception('Unable to update checker')
            flash('Unable to save checker. Please try again.', 'error')
            return page(500)
        if replacement:
            try:
                remove_script(old_path, app.config['UPLOAD_FOLDER'])
            except OSError:
                logging.warning('Unable to remove previous script')
        flash(f'Checker "{checker.name}" updated successfully.', 'success')
        return redirect(url_for('checker_details', checker_id=checker_id))
    
    return page()

@app.route('/api/execution_details/<int:execution_id>')
def execution_details_api(execution_id):
    """API endpoint for execution details"""
    execution = db.get_or_404(CheckerExecution, execution_id)
    
    return jsonify({
        'id': execution.id,
        'executed_at': isoformat_utc(execution.executed_at),
        'status': execution.status,
        'output': execution.output,
        'error_message': execution.error_message,
        'execution_time': execution.execution_time,
        'flag_found': execution.flag_found
    })

@app.errorhandler(404)
def not_found_error(error):
    if request.path.startswith('/api/'):
        return jsonify(error='Not found'), 404
    return render_template('404.html'), 404

@app.errorhandler(500)
def internal_error(error):
    db.session.rollback()
    if request.path.startswith('/api/'):
        return jsonify(error='Database or server unavailable'), 500
    return render_template('500.html'), 500

@app.errorhandler(400)
def bad_request(error):
    return render_template('request_error.html', title='Unable to submit form', message=error.description), 400

@app.errorhandler(413)
def upload_too_large(error):
    return render_template('request_error.html', title='Upload too large', message='Choose a file smaller than 16 MB and try again.'), 413
