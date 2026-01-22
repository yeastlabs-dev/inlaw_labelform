# labelform (Vercel + Python)

## ENV
- APP_PASSWORD = heslo pro přístup

## Local run (macOS/Linux)
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export APP_PASSWORD="nejake-heslo"
python3 api/index.py