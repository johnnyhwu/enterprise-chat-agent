# syntax=docker/dockerfile:1.7
# ---------------------------------------------------------------- stage 1: build
FROM node:22-alpine AS builder
WORKDIR /app
ENV CI=true NPM_CONFIG_FUND=false NPM_CONFIG_AUDIT=false NPM_CONFIG_UPDATE_NOTIFIER=false

COPY package.json package-lock.json* ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi

COPY . .
ARG VITE_ENABLE_DEV_IDENTITIES=true
ARG VITE_MODEL_LABEL="Enterprise Main Agent"
ENV VITE_ENABLE_DEV_IDENTITIES=$VITE_ENABLE_DEV_IDENTITIES VITE_MODEL_LABEL=$VITE_MODEL_LABEL

# Strict TypeScript gate + unit tests, then the production bundle.
RUN npx tsc --noEmit && npm test && npm run build

# ---------------------------------------------------------------- stage 2: runtime
FROM nginx:1.27-alpine AS runtime
RUN rm -f /etc/nginx/conf.d/default.conf
COPY nginx/security-headers.conf /etc/nginx/snippets/security-headers.conf
COPY nginx.conf /etc/nginx/conf.d/enterprise-chat-ui.conf
COPY --from=builder /app/dist /usr/share/nginx/html

EXPOSE 80
HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
  CMD wget -q -O /dev/null http://127.0.0.1/healthz || exit 1

CMD ["nginx", "-g", "daemon off;"]
