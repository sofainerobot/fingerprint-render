FROM python:3.13-slim
WORKDIR /app
COPY bot.py sites.json ./
CMD ["python", "bot.py"]
