# syntax=docker/dockerfile:1
# SwAIrm's HTTPS proxy: the official Caddy image, able to run without any privilege.
# The base image is pinned by digest; Dependabot raises security updates.
FROM caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0
# The binary carries a capability to open ports below 1024. Without any capability allowed
# (compose.yml), the system would refuse to run it; Caddy listens on 8080 and 8443 instead.
RUN setcap -r /usr/bin/caddy \
    && addgroup -S -g 10002 proxy \
    && adduser -S -D -H -u 10002 -G proxy -s /sbin/nologin proxy \
    && chown 10002:10002 /data /config \
    && chmod 700 /data /config
COPY Caddyfile /etc/caddy/Caddyfile
USER 10002:10002
EXPOSE 8080 8443
