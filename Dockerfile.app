FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md ./
COPY sentinel ./sentinel
COPY web ./web
RUN pip install --no-cache-dir .
EXPOSE 8000
CMD ["python", "-m", "sentinel"]
