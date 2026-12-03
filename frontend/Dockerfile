# Web image for the one-command demo: the built SPA behind nginx, which proxies /api to the api
# service (same origin, so the HTTP-only session cookie just works) and streams SSE unbuffered.
# Base images are pinned by digest, so a release's image is reproducible; Dependabot's docker
# entry moves the tag and the digest together.

FROM node:24-bookworm-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci
COPY . .
RUN npm run build

# nginx stable branch (1.30); a branch that is no longer current stops getting rebuilt. Stable
# minors are even, mainline minors odd: Dependabot ignores minor tag updates for this image (it
# would offer 1.31 mainline), so move to the next stable branch (1.32) by hand when it ships.
FROM nginxinc/nginx-unprivileged:1.30-alpine@sha256:f5116ed4606f3eb015dd4a8e28cb9b351476dc0ad4bc6e9f93b19cec130cdf03
# nginx.conf is a template: at start the image's entrypoint fills in ${API_UPSTREAM} (host:port
# of the api service, looked up once when nginx starts) and writes conf.d/default.conf. Only
# variables set in the environment are replaced, so nginx's own $variables are left alone.
ENV API_UPSTREAM=api:8000
COPY nginx.conf /etc/nginx/templates/default.conf.template
COPY nginx-security-headers.conf /etc/nginx/security-headers.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 8080
