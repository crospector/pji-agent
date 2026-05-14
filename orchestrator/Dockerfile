FROM python:3.10-slim

# System deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    procps wget curl gnupg libglib2.0-0 libnss3 libnspr4 \
    libdbus-1-3 libatk1.0-0 libatk-bridge2.0-0 libdrm2 \
    libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 \
    libxrandr2 libgbm1 libasound2 libpango-1.0-0 \
    libcairo2 libatspi2.0-0 libx11-xcb1 fonts-liberation \
    libgtk-3-0 libx11-6 libxext6 libxcb1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Python deps
RUN pip install --no-cache-dir \
    boto3 \
    camoufox[geoip] \
    playwright

# Install browsers
RUN python -m camoufox fetch

COPY config.py extractor.py opus_extractor.py stall_detector.py dashboard.py main.py ./

CMD ["python", "main.py"]
