# Appended to the pinned PHP 8.3.38 image recipe. No candidate code in the Docker build.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3 python3-venv \
    && python3 -m venv /opt/browser \
    && /opt/browser/bin/pip install --no-cache-dir playwright==1.49.1 \
    && /opt/browser/bin/python -m playwright install --with-deps chromium
ENV PATH="/opt/browser/bin:$PATH"
