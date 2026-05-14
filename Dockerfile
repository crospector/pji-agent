FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy

# Install system deps for Camoufox (Firefox-based) + ffmpeg
RUN apt-get update && apt-get install -y \
    ffmpeg \
    libgtk-3-0 \
    libdbus-glib-1-2 \
    libxt6 \
    libasound2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install Camoufox (anti-detect Firefox browser)
RUN python3 -m camoufox fetch

# Install Patchright's patched Chromium (fallback for turnstile solving)
RUN patchright install chromium

# Copy application code
COPY . .

# Set environment variables
ENV PYTHONPATH=/app/pinata/src
ENV AWS_DEFAULT_REGION=eu-west-3
ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["python", "run.py"]
