# Media Server & Scheduler Setup

## Overview
This repository contains the configuration and source code for the home media server and media scheduler services running on the remote Linux host.

### Services
1. **Media Server Stack** (media-server/)
   - Jellyfin (Port 8096)
   - Jellyseerr (Port 5055)
   - Radarr (Port 7878)
   - Sonarr (Port 8989)
   - Prowlarr (Port 9696)
   - qBittorrent (Port 8080 / 6881)

2. **Media Scheduler** (media-scheduler/)
   - FastAPI + APScheduler for automated playback scheduling
   - Network ADB integration with Android TV (Port 5555)
   - Plays playlists made in Jellyfin or Plex
   - Web frontend UI (Port 8081)

3. **Jellyfin plugin** (jellyfin-plugin/)
   - Schedule and play playlists from Jellyfin's Dashboard
