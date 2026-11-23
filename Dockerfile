FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py db.py package.py restore.py ./
COPY templates/ templates/

ENV GAZETTEER_DATABASE=/app/data/app.db \
    GAZETTEER_UPLOAD_DIR=/app/data/uploads \
    GAZETTEER_MAX_UPLOAD_BYTES=536870912 \
    PYTHONUNBUFFERED=1

EXPOSE 8000
VOLUME ["/app/data"]

# 大备份原包分段写盘可能较慢：放宽 worker 超时；
# 每个 worker 各自打开 SQLite（WAL），上传/恢复互不长时间持锁。
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", \
     "--timeout", "600", "--graceful-timeout", "30", \
     "--access-logfile", "-", "app:app"]
