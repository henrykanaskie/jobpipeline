FROM python:3.13.18-slim-trixie
WORKDIR /app
COPY pyproject.toml requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
COPY jobpipeline ./jobpipeline
RUN pip install --no-cache-dir --no-deps .
COPY db ./db
COPY config ./config
ENV PYTHONUNBUFFERED=1
