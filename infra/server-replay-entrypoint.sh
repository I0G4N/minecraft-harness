#!/bin/sh
set -eu
if [ "${ACCEPT_EULA:-false}" != "true" ]; then
    echo 'Set ACCEPT_EULA=true only after accepting https://aka.ms/MinecraftEULA' >&2
    exit 64
fi
if [ ! -f /data/server.properties ]; then
    cp /opt/minecraft/server.properties /data/server.properties
    if [ -n "${MC_SEED:-}" ]; then
        case "$MC_SEED" in
            '-'|*[!0-9-]*|?*-*) echo 'MC_SEED must be a signed integer or empty for a random world seed' >&2; exit 64 ;;
        esac
        printf '\nlevel-seed=%s\n' "$MC_SEED" >> /data/server.properties
    else
        printf '\nlevel-seed=\n' >> /data/server.properties
    fi
    if [ -n "${MAX_PLAYERS:-}" ]; then
        case "$MAX_PLAYERS" in
            ''|*[!0-9]*) echo 'MAX_PLAYERS must be a positive integer' >&2; exit 64 ;;
        esac
        [ "$MAX_PLAYERS" -ge 1 ] || { echo 'MAX_PLAYERS must be a positive integer' >&2; exit 64; }
        if grep -q '^max-players=' /data/server.properties; then
            sed -i "s/^max-players=.*/max-players=$MAX_PLAYERS/" /data/server.properties
        else
            printf 'max-players=%s\n' "$MAX_PLAYERS" >> /data/server.properties
        fi
    fi
fi
printf 'eula=true\n' > /data/eula.txt

# Point Fabric at the bundled read-only Vanilla 1.20.4 jar so startup is 100% offline.
if [ ! -f /data/fabric-server-launcher.properties ]; then
    printf 'serverJar=/opt/minecraft/server.jar\n' > /data/fabric-server-launcher.properties
fi

# Seed strictly green-zone ServerReplay configuration if absent.
replay_max_size="${MC_REPLAY_MAX_FILE_SIZE:-512MB}"
replay_max_duration="${MC_REPLAY_MAX_DURATION:-1h}"
case "$replay_max_size" in
    *[!0-9A-Za-z]*|'') echo "Invalid MC_REPLAY_MAX_FILE_SIZE: $replay_max_size" >&2; exit 64 ;;
esac
case "$replay_max_duration" in
    *[!0-9A-Za-z]*|'') echo "Invalid MC_REPLAY_MAX_DURATION: $replay_max_duration" >&2; exit 64 ;;
esac

if [ "${MC_REPLAY_SKIP_DEFAULT_CONFIG:-0}" != "1" ]; then
    replay_cfg_dir="/data/config/ServerReplay"
    replay_cfg="${replay_cfg_dir}/config.json"
    if [ ! -f "$replay_cfg" ]; then
        mkdir -p "$replay_cfg_dir" /data/recordings/players /data/recordings/chunks
        cat > "$replay_cfg" <<EOF
{
  "enabled": true,
  "world_name": "world",
  "server_name": "minecraft-harness",
  "chunk_recording_path": "/data/recordings/chunks",
  "player_recording_path": "/data/recordings/players",
  "player_recording_name": "{uuid}",
  "max_file_size": "${replay_max_size}",
  "restart_after_max_file_size": true,
  "max_duration": "${replay_max_duration}",
  "restart_after_max_duration": true,
  "recover_unsaved_replays": true,
  "include_compressed_in_status": false,
  "fixed_daylight_cycle": -1,
  "chunk_recorder_load_radius": -1,
  "pause_unloaded_chunks": false,
  "pause_notify_players": false,
  "notify_admins_of_status": false,
  "fix_carpet_bot_view_distance": false,
  "ignore_sound_packets": false,
  "ignore_light_packets": true,
  "ignore_chat_packets": false,
  "ignore_scoreboard_packets": false,
  "optimize_explosion_packets": true,
  "optimize_entity_packets": false,
  "record_voice_chat": false,
  "replay_server_ip": null,
  "replay_viewer_pack_port": 24464,
  "replay_download_port": 25585,
  "allow_downloading_replays": false,
  "player_predicate": {
    "type": "all"
  },
  "chunks": []
}
EOF
    fi
fi

control=${HARNESS_CONTROL_DIR:-/tmp/harness-control}
mkdir -p "$control"
chmod 0700 "$control"
rm -f "$control/console"
mkfifo -m 0600 "$control/console"
exec 3<> "$control/console"
printf '%s\n' "$$" > "$control/java.pid"
touch "$control/started"
exec java -Xms${JAVA_XMS:-1G} -Xmx${JAVA_XMX:-4G} \
    -Dfabric.addMods=/opt/minecraft/mods \
    -Dfabric.gameJarPath=/opt/minecraft/server.jar \
    -Dfabric.skipMcProvider=false \
    -Dfabric.systemLibraries=/opt/minecraft/libraries \
    -jar /opt/minecraft/.fabric/server/fabric-loader-server-0.20.1-minecraft-1.20.4.jar nogui < "$control/console"
