FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# ffmpeg режет и конвертирует, flac проверяет целостность FLAC,
# tzdata нужна, чтобы переменная TZ влияла на время в логах.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg flac tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install .

# Не root. Другого пользователя можно задать при запуске: docker run --user UID:GID.
USER 1000:1000

ENTRYPOINT ["muzikoved"]
EXPOSE 8790
CMD ["serve"]
