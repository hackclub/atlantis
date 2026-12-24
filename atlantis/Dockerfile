# unc reads the CAD files shown on the review pages and caca draws them. They
# are JavaScript and WebAssembly that Django serves as static files, so Node
# only installs them.
FROM node:22-slim AS js
WORKDIR /js
COPY package.json .npmrc ./
# Every build takes the newest of both. These files change when a version comes
# out, which stops Docker reusing the install it kept from the last build.
ADD https://registry.npmjs.org/@arcaege/unc/latest /tmp/unc-latest.json
ADD https://registry.npmjs.org/@arcaege/caca/latest /tmp/caca-latest.json
RUN npm install --no-audit --no-fund

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# ffmpeg is the inactivity checker: one pass per compiled timelapse video, so
# neither check_timelapse_activity nor the check a new journal kicks off can
# run at all without it on PATH. --no-install-recommends keeps that to the
# codecs and leaves out the desktop stack apt would otherwise drag in.
#
# tzdata is named rather than left to the base image: challenge weeks are cut
# in Eastern, and scheduler.sh times snapshot_metrics (23:59) and remind_week
# (Saturday 6pm) off it with `TZ=... date`. Without the zone files both Django
# and date fall back to UTC without a word.
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    ffmpeg \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY --from=js /js/node_modules ./node_modules

# The commit this image was built from, which Sentry uses as the release when
# SENTRY_RELEASE isn't set. The image has no .git to read it from, so it comes
# in as a build arg (see docker-compose.yml). Declared after the slow layers so
# a new commit doesn't rebuild them.
ARG SOURCE_COMMIT=""
ENV SOURCE_COMMIT=$SOURCE_COMMIT

EXPOSE 8000

CMD sh -c "python manage.py migrate && python manage.py collectstatic --noinput && gunicorn atlantis.wsgi:application --config gunicorn.conf.py"