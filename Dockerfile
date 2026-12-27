FROM python:3.11-slim
LABEL org.opencontainers.image.source="https://github.com/Soon156/discord-bot-ip"
LABEL org.opencontainers.image.description="Discord bot for managing Minecraft servers in Docker"
LABEL org.opencontainers.image.licenses="MIT"
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY LICENSE server_manager_bot.py ./
ENV PYTHONUNBUFFERED=1
CMD ["python", "server_manager_bot.py"]
