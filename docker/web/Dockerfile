# The browser image, and the only image here that needs the network at build time.
#
# The main image is built with no network on purpose. This one cannot be: it carries
# Chromium, and the base image's python package layout is not something to guess. So
# the package is installed here, for the interpreter the sidecar actually runs, and
# the pin matches the browsers already present in the base image.
FROM mcr.microsoft.com/playwright/python:v1.49.0-noble

ENV PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

RUN python3 -m pip install --no-cache-dir --disable-pip-version-check "playwright==1.49.0" \
 && python3 -c "import playwright, sys; print('playwright on', sys.executable)"

WORKDIR /web
