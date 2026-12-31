# Media Scheduler plugin for Jellyfin

Adds a **Media Scheduler** page to Jellyfin's Dashboard (under Plugins). It lists your Jellyfin video
playlists and lets you play or schedule them on the TV. Administrators only.

The plugin is only a page: the Media Scheduler (`../media-scheduler`) keeps the timers and controls the TV.
Requests go browser -> Jellyfin -> scheduler, and only the calls the page needs are passed on.

## Build

Needs the .NET 10 SDK, and the DLLs of the Jellyfin version it will run on:

```bash
mkdir -p lib
ssh aaron@192.168.1.21 'docker exec jellyfin tar -C /usr/lib/jellyfin/bin -cf - MediaBrowser.Common.dll MediaBrowser.Controller.dll MediaBrowser.Model.dll Jellyfin.Data.dll Jellyfin.Extensions.dll Jellyfin.Database.Implementations.dll' | tar -C lib -xf -
dotnet build -c Release -o dist
```

## Install

1. Put `Jellyfin.Plugin.MediaScheduler.dll` and `meta.json` in `/config/data/plugins/Media Scheduler_1.0.0.0/`
   in the Jellyfin container, owned by `abc`.
2. Restart Jellyfin when nobody is watching.
3. Open Dashboard > Media Scheduler > Connection and enter the scheduler's address, e.g. `http://192.168.1.21:8081`.

After a major Jellyfin update the plugin may be disabled. Update `targetAbi` in `meta.json`, rebuild, and install again.
To remove it, delete its folder and restart Jellyfin.
