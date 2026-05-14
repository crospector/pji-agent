FROM python:3.11-slim

# System deps for Camoufox/Firefox + Pillow
RUN apt-get update && apt-get install -y --no-install-recommends \
    procps wget curl gnupg \
    libglib2.0-0 libnss3 libnspr4 \
    libdbus-1-3 libatk1.0-0 libatk-bridge2.0-0 libdrm2 \
    libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 \
    libxrandr2 libgbm1 libasound2 libpango-1.0-0 \
    libcairo2 libatspi2.0-0 libx11-xcb1 fonts-liberation \
    libgtk-3-0 libx11-6 libxext6 libxcb1 \
    libjpeg-dev zlib1g-dev libpng-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Python deps
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install Camoufox browser binary
RUN python -m camoufox fetch

# Copy application code
COPY config.py main.py journey_tester.py evidence_collector.py \
     s3_uploader.py dynamo_writer.py validator.py dashboard.py ./

# State directory (volume mount point)
RUN mkdir -p /app/journey_state

CMD ["python", "main.py"]
