#!/usr/bin/env bash
set -e

echo "Starting Austria Express..."
echo "Compiling public Tailwind CSS..."
mkdir -p app/static/css
npx --yes tailwindcss@3.4.17 -c tools/tailwind-public.config.cjs -i tools/tailwind-public.css -o app/static/css/tailwind-public-v1.css --minify
test -s app/static/css/tailwind-public-v1.css
echo "Preparing optimized brand assets..."
python tools/optimize_brand_assets.py
echo "Running database initialization..."
flask --app run.py init-db

echo "Starting Gunicorn..."
exec gunicorn run:app --access-logfile - --error-logfile -
