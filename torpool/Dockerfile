# Modern Tor SOCKS proxy for Poopak. Upstream's zeta0/alpine-tor ships
# Tor 0.3.0 (2018), which cannot reach v3 onion services.
FROM alpine:3.20
RUN apk add --no-cache tor
COPY torrc /etc/tor/torrc
EXPOSE 5566
CMD ["tor", "-f", "/etc/tor/torrc"]
