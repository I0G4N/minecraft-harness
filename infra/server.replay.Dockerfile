ARG JAVA_IMAGE=docker.io/library/eclipse-temurin:21-jre-jammy
FROM ${JAVA_IMAGE}
RUN groupadd --gid 1000 minecraft && useradd --uid 1000 --gid 1000 --no-create-home minecraft \
    && mkdir -p /data /opt/minecraft/mods && chown 1000:1000 /data
RUN command -v timeout && command -v flock && command -v stat
COPY .cache/server-1.20.4.jar /opt/minecraft/server.jar
COPY .cache/replay/fabric-server-launch.jar /opt/minecraft/fabric-bootstrap.jar
COPY .cache/replay/mods/ /opt/minecraft/mods/
COPY replay-server-lock.json /opt/minecraft/replay-server-lock.json
# Pre-bake Fabric loader, libraries, remapped jars, and processed mods into /opt/minecraft
# so the runtime container launches 100% offline with --network none --read-only.
RUN set -eu \
    && cd /opt/minecraft \
    && printf 'serverJar=/opt/minecraft/server.jar\n' > /opt/minecraft/fabric-server-launcher.properties \
    && printf 'eula=false\n' > /opt/minecraft/eula.txt \
    && java -Dfabric.addMods=/opt/minecraft/mods \
            -Dfabric.gameJarPath=/opt/minecraft/server.jar \
            -Dfabric.installer.server.gameJar=/opt/minecraft/server.jar \
            -jar /opt/minecraft/fabric-bootstrap.jar nogui || true \
    && test -f /opt/minecraft/.fabric/server/fabric-loader-server-0.20.1-minecraft-1.20.4.jar \
    && test -d /opt/minecraft/libraries \
    && test -d /opt/minecraft/versions/1.20.4 \
    && if [ -f /opt/minecraft/logs/latest.log ]; then cat /opt/minecraft/logs/latest.log; fi \
    && rm -rf /opt/minecraft/logs /opt/minecraft/eula.txt /opt/minecraft/server.properties /opt/minecraft/config
COPY server.properties /opt/minecraft/server.properties
COPY server-replay-entrypoint.sh /opt/minecraft/entrypoint.sh
COPY harness-control /usr/local/bin/harness-control
RUN chmod -R a+rX /opt/minecraft && chmod 0755 /opt/minecraft/entrypoint.sh /usr/local/bin/harness-control
USER 1000:1000
WORKDIR /data
EXPOSE 25565
ENTRYPOINT ["/bin/sh", "/opt/minecraft/entrypoint.sh"]
