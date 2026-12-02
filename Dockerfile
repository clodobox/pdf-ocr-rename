FROM ubuntu:24.04

RUN apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get upgrade -y && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        python3 \
        tzdata \
        python3-pikepdf \
        python3-pdfminer \
        python3-yaml \
        python3-watchdog \
        ocrmypdf \
        ghostscript \
        tesseract-ocr \
        tesseract-ocr-fra \
        tesseract-ocr-deu \
        tesseract-ocr-eng \
        tesseract-ocr-osd \
        pngquant \
        jbig2 && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY src/ /app/src/
COPY config.yml /app/config.yml

RUN mkdir -p /app/input /app/processed /app/log /app/error && \
    chown 1032:100 /app/input /app/processed /app/log /app/error

ENV PYTHONUNBUFFERED=1

USER 1032:100

ENTRYPOINT ["python3", "src/app.py"]
