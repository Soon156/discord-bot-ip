FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server_manager_bot.py .
ENV PYTHONUNBUFFERED=1
CMD ["python", "server_manager_bot.py"]
