FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt "uvloop>=0.21,<1" "httptools>=0.6,<1" && useradd -m tomato && chown tomato /app
COPY dispatch.py main.py support.py tracking.py studio.html ./
USER tomato
ENV PYTHONUNBUFFERED=1
CMD ["sh","-c","exec uvicorn main:app --no-access-log --host 0.0.0.0 --port ${PORT:-8000}"]
