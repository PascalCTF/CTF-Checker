# CTF Checker Manager

<p>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Flask-000000?logo=flask&logoColor=white" alt="Flask">
  <img src="https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white" alt="Docker">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0-blue" alt="License: GPL-3.0"></a>
</p>

Run Python checkers for CTF challenges and track their results in a web dashboard. Active checkers run every minute, with execution history, captured output, and expected flag validation.

## Run

From the repository root:

```bash
docker compose up -d --build
```

Open <http://localhost:37235>. PostgreSQL and uploaded scripts are persisted in Docker volumes.

The tool has no authentication and executes uploaded scripts. Restrict access to trusted operators and set `SESSION_SECRET` and change the database credentials before deployment.

## Use

1. Open **Add Checker** and upload a Python script, or use the bulk upload page for a ZIP archive.
2. Enter the expected flag and any environment variables the script needs, such as `URL`, `HOST`, or `PORT`.
3. View results on the dashboard. Open a checker to inspect its output, edit its settings, or enable or disable it.

Checkers must finish within 30 seconds, exit with code zero, and print the expected flag to standard output.

View logs:

```bash
docker compose logs -f web scheduler
```

Stop the services:

```bash
docker compose down
```

After updating the repository, rebuild and restart:

```bash
docker compose up -d --build
```

## Hosting under `/checkers/`

Links, forms, redirects and API requests use relative URLs. No `APPLICATION_ROOT`
or forwarded headers are needed when the proxy strips the mount prefix. The
site at `/` can be a completely separate application.

For nginx, the trailing slash on `proxy_pass` strips `/checkers/`:

```nginx
location = /checkers {
    return 308 /checkers/;
}
location /checkers/ {
    proxy_pass http://127.0.0.1:37235/;
    proxy_set_header Host $host;
}
```

The same configuration works for another path, including `/tools/checkers/`.
Keep the redirect to the trailing slash: browsers need it to resolve links from
an application's landing page. Direct local access at `http://localhost:37235/`
continues to work. `/dashboard` redirects within the current mount.

Existing deployments that forward the full path can keep their optional
`APPLICATION_ROOT=/checkers` setting. Standard WSGI `SCRIPT_NAME` mounts and
trusted `X-Forwarded-Prefix` configurations also remain supported. Set
`TRUST_PROXY_HEADERS=1` only behind a proxy that overwrites those headers.

## Checker files and scheduling

The `web` service handles the dashboard. The `scheduler` service runs immediately
on startup and then once per minute, without overlapping cycles. Docker restarts
it independently if it exits. Long cycles delay the next run; checkers run in
sequence. The dashboard shows the last cycle time and highlights overdue cycles.

Each script has a 30 second timeout and a combined 1 MB output limit; up to 16 KB
of stdout and stderr is retained per execution. Timeouts stop the script's
process group. A missing script records an error instead of retaining an old
successful status. Flag comparison is case sensitive and requires exit code zero.
Execution history retains the latest 100 results per checker; the details page
shows the latest 50. API timestamps use UTC; the details page displays UTC times.

ZIP imports keep each checker's whole directory, including helper modules and
data files. Use `checker.py` or `check.py` as the entry point, or set `"script"`
to a filename in `metadata.json` when the directory has multiple scripts. A
single Python file is also recognized. Imports validate the entire batch before
committing, with limits of 500 archive entries and 32 MB expanded size. Uploads
are limited to 16 MB. Invalid forms keep entered text and environment values;
select the upload again after correcting an error.

Missing imported modules are installed before execution, with a separate
120 second installation timeout. These packages persist in the uploads volume.
Some Python import names differ from their package names; common aliases are
handled, but custom dependencies should be added to `pyproject.toml` and the
exported `requirements.txt` before rebuilding. Uploads execute as the container
user and are intended for trusted operators.

## Validation

```bash
.venv/bin/python -m unittest discover -s tests -v
node --test tests/dashboard.test.cjs
```

The dashboard refreshes every 30 seconds while visible. Summary cards, filters,
and connection status update together. New and removed checkers update the table
without clearing filters; a first checker added to the empty dashboard reloads it.
Success rate excludes checkers that have not run yet. Toggle and delete actions require POST
forms with a session CSRF token. Bulk ZIP imports validate paths, expanded size,
metadata, and scripts before committing the batch.
