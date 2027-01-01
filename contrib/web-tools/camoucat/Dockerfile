# Camoucat (a Firefox built for scraping, formerly Camoufox) as an MCP server over HTTP.
FROM node:24-bookworm-slim
WORKDIR /opt/camoucat
COPY package.json package-lock.json ./
# The libraries Firefox needs, then the browser itself. `camoucat fetch` takes the release this
# version of the package was tested with.
RUN npm ci --omit=dev --no-audit --no-fund \
    && npx playwright-core install-deps firefox \
    && rm -rf /var/lib/apt/lists/* /root/.npm
USER node
RUN npx camoucat fetch
COPY server.mjs ./
EXPOSE 8982
CMD ["node", "server.mjs"]
