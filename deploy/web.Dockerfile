# The web app, built and served by Caddy, which also passes /api/* to ARC.
FROM node:24-slim AS build
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend ./
RUN npm run build

FROM caddy:2-alpine
COPY deploy/Caddyfile /etc/caddy/Caddyfile
COPY --from=build /web/dist /srv
# New volumes take this owner, so Caddy can run without root.
RUN chown -R 1000:1000 /data /config
USER 1000:1000
