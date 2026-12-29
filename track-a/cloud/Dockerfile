FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml ./
COPY telehealth_cloud ./telehealth_cloud
RUN pip install --no-cache-dir . && useradd --system --uid 10001 --no-create-home telehealth
USER telehealth

EXPOSE 8080
CMD ["telehealth-cloud", "serve", "--host", "0.0.0.0", "--port", "8080"]
