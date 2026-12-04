FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY --chown=65532:65532 launcher.py index.html ./

USER 65532:65532

EXPOSE 8080

CMD ["python3", "-u", "/app/launcher.py"]
