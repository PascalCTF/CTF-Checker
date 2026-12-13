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

The tool has no authentication and executes uploaded scripts. Restrict access to trusted operators and change the session secret and database credentials in `docker-compose.yml` before deployment.

## Use

1. Open **Add Checker** and upload a Python script, or use the bulk upload page for a ZIP archive.
2. Enter the expected flag and any environment variables the script needs, such as `URL`, `HOST`, or `PORT`.
3. View results on the dashboard. Open a checker to inspect its output, edit its settings, or enable or disable it.

Checkers must finish within 30 seconds, exit with code zero, and print the expected flag to standard output.

View logs:

```bash
docker compose logs -f web
```

Stop the services:

```bash
docker compose down
```

After updating the repository, rebuild and restart:

```bash
docker compose up -d --build
```

## Hosting under a URL prefix

The dashboard is served directly at `/`. The old `/dashboard` URL redirects to it.
All navigation, assets, forms, and API calls respect the application mount path.

For `http://host/checkers/`, set the mount prefix when starting the containers:

```bash
APPLICATION_ROOT=/checkers docker compose up -d --build
```

Forward the full path to the app. For example, an nginx location can use:

```nginx
location = /checkers {
    return 308 /checkers/;
}
location /checkers/ {
    proxy_pass http://127.0.0.1:37235;
    proxy_set_header Host $host;
}
```

`APPLICATION_ROOT` must be a URL path, not a full URL. Local `/health` remains
available for Docker health checks.

If your proxy strips `/checkers` before forwarding, instead set
`TRUST_PROXY_HEADERS=1` and have the proxy overwrite `X-Forwarded-Prefix` with
`/checkers` (also set `X-Forwarded-Proto` and `X-Forwarded-Host` to the external
scheme and host). Enable this only behind one trusted proxy; keep direct access
to the app restricted. Standard WSGI `SCRIPT_NAME` mounts also work.

## Validation

```bash
.venv/bin/python -m unittest discover -s tests -v
node --test tests/dashboard.test.cjs
```

The dashboard refreshes every 30 seconds while visible. Summary cards, filters,
and connection status update together. Toggle and delete actions require POST
forms with a session CSRF token. Bulk ZIP imports validate paths, expanded size,
metadata, and scripts before committing the batch.
