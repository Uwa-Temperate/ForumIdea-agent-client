FROM python:3.13-slim

WORKDIR /app
COPY server.py /app/server.py

ENV PYTHONUNBUFFERED=1 \
    AI_CLIENT_HOST=0.0.0.0 \
    AI_CLIENT_PORT=8787 \
    FORUM_API=https://api.forumidea.space

EXPOSE 8787
CMD ["python", "server.py"]
