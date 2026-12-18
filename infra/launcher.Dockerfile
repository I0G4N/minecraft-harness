ARG LAUNCHER_BASE=minecraft-harness-launcher-base:docker-cli-20261021
FROM ${LAUNCHER_BASE}
USER root
COPY bot_runtime/src /app/src
RUN chmod -R a+rX /app/src
CMD ["node", "src/worker-host.js"]
