FROM alpine:3.20
RUN apk add --no-cache tor
COPY torrc /etc/tor/torrc
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
EXPOSE 5566 9051
ENTRYPOINT ["/entrypoint.sh"]
