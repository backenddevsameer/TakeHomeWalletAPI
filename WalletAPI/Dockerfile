FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py wallet.py schema.sql ./WalletAPI/
COPY tests/ ./WalletAPI/tests/
USER 10001:10001

CMD ["waitress-serve", "--listen=0.0.0.0:8080", "--call", "WalletAPI.app:create_app"]
