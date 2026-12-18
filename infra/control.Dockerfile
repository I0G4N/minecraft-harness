ARG BOT_IMAGE=minecraft-harness-bot:research
FROM ${BOT_IMAGE}
USER root
COPY bot_runtime/src /app/src
RUN chmod -R a+rX /app/src
USER node
CMD ["node", "src/server.js"]
