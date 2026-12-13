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
