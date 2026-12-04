FROM python:3.12-slim AS runtime

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py wallet.py schema.sql benchmark.py admin.py tls_init.py observability.py client_auth.py archive.py idempotency.py ./WalletAPI/
COPY tests/ ./WalletAPI/tests/
USER 10001:10001

CMD ["waitress-serve", "--listen=0.0.0.0:8080", "--max-request-body-size=16384", "--max-request-header-size=16384", "--channel-timeout=30", "--call", "WalletAPI.app:create_app"]

FROM runtime AS aws
ADD --chmod=0444 https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem /app/rds-ca-bundle.pem

FROM runtime AS local
