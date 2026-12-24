FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

# Копируем только код Alarm Bot. Реальный .env остаётся на сервере.
COPY main.py config.py handlers.py ./

# Для работы этого бота права root не нужны.
USER 10001:10001
CMD ["python", "-u", "main.py"]
