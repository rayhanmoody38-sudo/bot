#!/usr/bin/env bash
# One-shot installer for VPS (Ubuntu/Debian)
set -e
cd "$(dirname "$0")"

echo "📦 Creating virtualenv…"
python3 -m venv venv

echo "📦 Installing pip packages…"
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r requirements.txt

echo "🌐 Installing Playwright Chromium…"
./venv/bin/playwright install chromium
# System libs (needs sudo)
sudo ./venv/bin/playwright install-deps chromium || true

echo ""
echo "✅ Setup complete!"
echo ""
echo "Next steps:"
echo "  1) cp .env.example .env   &&   nano .env"
echo "  2) ./venv/bin/python app.py"
echo "  3) Open Telegram → /start"