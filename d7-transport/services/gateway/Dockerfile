FROM nginx:1.27-alpine
COPY nginx.conf /etc/nginx/nginx.conf
USER 101:101
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s \
  CMD wget -q -O /dev/null http://127.0.0.1:8080/health || exit 1
