FROM python:3.12-slim
ENV DEBIAN_FRONTEND=noninteractive PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm git && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir pytest \
 && npm install --global jest@30
WORKDIR /workspace
RUN useradd --uid 10001 --create-home sentinel
USER 10001:10001
CMD ["python", "-m", "pytest", "-q"]

