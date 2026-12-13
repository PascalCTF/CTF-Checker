"""Validation and file ownership shared by single uploads and ZIP imports."""
import ast
import importlib.util
from pathlib import Path
import re
import shutil
import sys


def find_dependencies(source):
    tree = ast.parse(source)
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            imports.add(node.module.split('.')[0])
    missing = []
    for name in sorted(imports - sys.stdlib_module_names):
        try:
            installed = importlib.util.find_spec(name) is not None
        except (ValueError, ImportError):
            installed = False
        if not installed:
            missing.append(name)
    return missing


def validate_fields(name, flag, env):
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        raise ValueError('Enter a checker name of up to 100 characters.')
    if not isinstance(flag, str) or not flag.strip() or len(flag.strip()) > 255:
        raise ValueError('Enter an expected flag of up to 255 characters.')
    if not isinstance(env, dict):
        raise ValueError('Environment variables must be an object of strings.')
    for key, value in env.items():
        if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
            raise ValueError('Environment variable names must use letters, numbers and underscores, and cannot start with a number.')
        if not isinstance(value, str) or '\x00' in value:
            raise ValueError('Environment variable values must be strings without null characters.')
    return name.strip(), flag.strip(), env


def environment_rows(form):
    return [(value, form.get('env_value_' + key[len('env_key_'):], ''))
            for key, value in form.items() if key.startswith('env_key_')]


def parse_environment(form):
    result = {}
    for key, value in environment_rows(form):
        key = key.strip()
        if not key:
            if value:
                raise ValueError('Give every environment variable a name.')
            continue
        if key in result:
            raise ValueError(f'Environment variable {key} is listed more than once.')
        # Empty values and intentional whitespace are valid environment values.
        result[key] = value
    return result


def remove_script(path, upload_folder):
    """Remove an owned script or its complete imported bundle."""
    script = Path(path).absolute()
    root = Path(upload_folder).absolute()
    if script.parent.parent == root and re.fullmatch(r'[0-9a-f]{32}', script.parent.name):
        shutil.rmtree(script.parent, ignore_errors=False)
    elif script.parent == root:
        script.unlink(missing_ok=True)
    else:
        raise OSError('Script is outside the upload directory')
