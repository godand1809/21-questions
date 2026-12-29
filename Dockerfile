FROM python:3.13-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py round_rules.py ./
# Run as an ordinary user; /data is the only place the app may write.
RUN useradd --system --uid 10001 q21 && install -d -o q21 -m 700 /data
USER q21
ENV Q21_DB_PATH=/data/q21.db PYTHONDONTWRITEBYTECODE=1
EXPOSE 5000
CMD ["gunicorn", "app:app", "--workers", "2", "--threads", "4", "--bind", "0.0.0.0:5000"]
