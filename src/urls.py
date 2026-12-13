"""Keep navigation inside the public mount, even when a proxy strips it."""
import posixpath
from urllib.parse import quote, urlsplit, urlunsplit

from flask import has_request_context, request, url_for as flask_url_for


def url_for(endpoint, **values):
    target = flask_url_for(endpoint, **values)
    if not has_request_context() or values.get('_external'):
        return target
    parts = urlsplit(target)
    if parts.netloc or parts.scheme:
        return target
    # SCRIPT_NAME is already present in Flask's URL. Remove it before comparing
    # with PATH_INFO, which contains only the application's internal route.
    path = parts.path
    if request.script_root:
        path = path[len(quote(request.script_root, safe='/%')):] or '/'
    relative = posixpath.relpath(path, posixpath.dirname(request.path))
    if path.endswith('/'):
        relative = relative.rstrip('/') + '/'
    if relative == '.':
        relative = './'
    # A colon in a first path segment must never turn a local URL into a scheme.
    if not relative.startswith('.'):
        relative = './' + relative
    return urlunsplit(('', '', relative, parts.query, parts.fragment))
