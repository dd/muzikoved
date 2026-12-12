FROM python:3.12-slim

# ffmpeg режет и конвертирует, flac проверяет целостность FLAC.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg flac \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

ENV MUZIKOVED_CONFIG=/config/config.yaml
VOLUME ["/config", "/data"]

ENTRYPOINT ["muzikoved"]
CMD ["--help"]
