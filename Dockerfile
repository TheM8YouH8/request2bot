FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 10001 bot \
    && useradd --uid 10001 --gid bot --no-create-home --shell /usr/sbin/nologin bot \
    && install -d -o bot -g bot -m 0750 /app/data \
    && touch /app/data/.keep

COPY bot.py categories.py channels.py incidents.py reminders.py reports.py storage.py ./

USER bot

ENTRYPOINT ["python", "bot.py"]
