# SOURCE_IMAGE must be the immutable, reviewed dashboard image digest whose
# source matches the dashboard checkout used as this build context.
ARG SOURCE_IMAGE
FROM ${SOURCE_IMAGE}

COPY --chmod=755 entrypoint.sh /app/entrypoint.sh
COPY app.py nginx.spcs.conf origin_logging.py origin_logging.json /app/
COPY components/map/maplibre_tiles.js /app/components/map/maplibre_tiles.js
