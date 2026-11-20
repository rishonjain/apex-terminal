# Builds only the AIS relay (no dependencies). Env it needs: AISSTREAM_API_KEY, AIS_RELAY_TOKEN. PORT is set by the host.
FROM node:22-slim
WORKDIR /app
COPY ais-relay.mjs .
RUN mkdir -p /app/data && chown -R node:node /app
ENV AIS_RELAY_HOST=0.0.0.0 AIS_DATA_FILE=/app/data/ais-vessels.json
USER node
CMD ["node", "ais-relay.mjs"]
