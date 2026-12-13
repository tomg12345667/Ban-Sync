FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py core.py db.py ./

RUN useradd --create-home bansync
USER bansync

CMD ["python", "bot.py"]
