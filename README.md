# Multi BM Suite — Headless Bot

Runs 24/7 on any VPS. **No GUI. No visible browser. Telegram only.**

## Install (Ubuntu/Debian VPS)

```bash
sudo apt update && sudo apt install -y python3 python3-venv python3-pip
git clone <your-repo> multi-bm-suite   # or upload files via scp
cd multi-bm-suite
chmod +x install.sh && ./install.sh

cp .env.example .env
nano .env      # set BOT_TOKEN

./venv/bin/python app.py