# Printwarden: the dashboard, the watcher and the claude.ai connector in one container.
# Build:  docker build -t printwarden .
# Run:    docker compose up   (see docker-compose.yml; first run opens a setup page, nothing to edit by hand)
FROM python:3.12-slim

# curl: listing and sending files to the printer's card. ffmpeg: timelapse videos and a USB webcam.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY printer_control printer_control

# Not root: the program faces your network and, optionally, the internet. A USB webcam needs the container's
# user in the host's `video` group (see docker-compose.yml). config.toml and data/ (history, ratings, models)
# live in the /data volume, so they survive an update.
RUN useradd --system --uid 1000 --create-home --home-dir /home/printwarden printwarden \
 && mkdir -p /data && chown printwarden /data
ENV PRINTWARDEN_HOME=/data PYTHONUNBUFFERED=1
VOLUME /data
USER printwarden
EXPOSE 8080
CMD ["python", "-m", "printer_control"]
