FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

EXPOSE 8000

# 容器内以非 root 用户运行
RUN useradd --create-home --uid 10001 appuser
USER appuser

CMD ["python", "app/app.py"]
