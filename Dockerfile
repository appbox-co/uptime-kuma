FROM louislam/uptime-kuma:2

RUN apt-get update && \
    apt-get install -y --no-install-recommends bash curl gosu && \
    rm -rf /var/lib/apt/lists/*

ADD entrypoint.sh /entrypoint.sh
ADD moduser.sh /moduser.sh
COPY appbox-installed-callback /usr/local/bin/appbox-installed-callback

RUN chmod +x /entrypoint.sh /moduser.sh /usr/local/bin/appbox-installed-callback

ENTRYPOINT ["/entrypoint.sh"]
CMD ["node", "server/server.js"]

EXPOSE 3001
