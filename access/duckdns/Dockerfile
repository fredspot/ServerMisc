FROM alpine:3.20
RUN apk add --no-cache curl bind-tools \
    && mkdir -p /state && chown 65534:65534 /state
COPY update.sh /usr/local/bin/update.sh
RUN chmod 755 /usr/local/bin/update.sh
USER 65534:65534
CMD ["/usr/local/bin/update.sh"]
