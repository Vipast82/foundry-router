# Owns the network the web tools share and refuses private addresses in it. See fence.sh.
FROM debian:trixie-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends iptables \
    && rm -rf /var/lib/apt/lists/*
COPY fence.sh /fence.sh
RUN sed -i 's/\r$//' /fence.sh && chmod 755 /fence.sh
ENTRYPOINT ["/fence.sh"]
