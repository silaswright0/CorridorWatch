FROM python:3.12.8-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MPLCONFIGDIR=/tmp/matplotlib
WORKDIR /app
COPY api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY api/corridorwatch ./corridorwatch
RUN useradd -r -u 10001 app
USER app
EXPOSE 8000
CMD ["uvicorn", "corridorwatch.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
