#!/bin/sh

exec gunicorn --bind 0.0.0.0:5000 --access-logfile - --error-logfile - "src.main:app"
