FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir pillow
WORKDIR /app
COPY . .
EXPOSE 8080
CMD ["python", "carousel.py", "--serve", "--subreddit", "AskReddit", "--top", "3", "--slides", "5", "--loop-hours", "24"]
