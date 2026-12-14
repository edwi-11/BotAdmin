FROM python:3.12-slim
# ffmpeg lo necesita el bot de música (conversión a MP3)
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
VOLUME ["/app/database", "/app/receipts", "/app/backups", "/app/logs"]
# Arranca TODOS los bots configurados (moderación, cleaner, anunciador, publicidad, música)
CMD ["python", "run_all.py"]
