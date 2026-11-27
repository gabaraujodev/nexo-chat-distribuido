FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --create-home --uid 10001 nexo
COPY backend ./backend
COPY frontend ./frontend
RUN mkdir /data && chown nexo:nexo /data
USER nexo
EXPOSE 8080
CMD ["python", "-m", "uvicorn", "backend.gateway:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log", "--ws-max-size", "65536"]
