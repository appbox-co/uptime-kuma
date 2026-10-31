# Uptime Kuma 2.2.1, pinned by digest (the version the "2" release ran).
FROM louislam/uptime-kuma:2.2.1@sha256:7337368a77873f159435de9ef09567f68c31285ed5f951dec36256c4b267ee44

RUN apt-get update && \
    apt-get install -y --no-install-recommends bash curl gosu && \
    rm -rf /var/lib/apt/lists/*

ADD entrypoint.sh /entrypoint.sh
ADD moduser.sh /moduser.sh
COPY appbox-installed-callback /usr/local/bin/appbox-installed-callback
COPY appbox-kuma-admin /usr/local/bin/appbox-kuma-admin

RUN chmod +x /entrypoint.sh /moduser.sh /usr/local/bin/appbox-installed-callback \
        /usr/local/bin/appbox-kuma-admin && \
    node -e "require(require.resolve('socket.io-client', { paths: ['/app'] }))"

ENTRYPOINT ["/entrypoint.sh"]
CMD ["node", "server/server.js"]

EXPOSE 3001
