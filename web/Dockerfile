# The web app's own image: built to static files, served by nginx, which sends everything else to the API. It holds
# no secret and mounts nothing, so rebuilding it never touches audit-api (docker-compose.yml, service audit-web).
FROM node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS build
WORKDIR /web
ENV NEXT_TELEMETRY_DISABLED=1
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
RUN npm run build && node scripts/nginx-routes.mjs > /web/routes.conf

FROM nginxinc/nginx-unprivileged:1.29-alpine@sha256:0c79d56aee561a1d81c63f00eee5fb5fe29279560cdc55e91425133104c7fbe6
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY nginx-headers.conf /etc/nginx/audit-headers.conf
COPY nginx-proxy.conf /etc/nginx/audit-proxy.conf
COPY --from=build /web/routes.conf /etc/nginx/routes.conf
# Its own folder: the base image keeps a welcome page in /usr/share/nginx/html, which would answer / in place of the API.
COPY --from=build /web/out /srv/web
