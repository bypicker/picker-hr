# Picker HR — صورة التشغيل (Railway أو أي سيرفر فيه Docker)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PICKER_TZ=Asia/Riyadh

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend backend
COPY frontend frontend

WORKDIR /app/backend
EXPOSE 8000
# عملية وحدة: الجدولة والإشعارات ومزامنة أودو داخلها، وقاعدة البيانات SQLite
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
