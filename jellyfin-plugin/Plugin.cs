using MediaBrowser.Common.Configuration;
using MediaBrowser.Common.Plugins;
using MediaBrowser.Model.Plugins;
using MediaBrowser.Model.Serialization;

namespace Jellyfin.Plugin.MediaScheduler;

public class PluginConfiguration : BasePluginConfiguration
{
    /// <summary>Address of the Media Scheduler as the Jellyfin server sees it, e.g. http://192.168.1.10:8081.</summary>
    public string SchedulerUrl { get; set; } = string.Empty;
}

/// <summary>Adds the Media Scheduler page to the dashboard menu. The scheduler itself runs elsewhere.</summary>
public class Plugin : BasePlugin<PluginConfiguration>, IHasWebPages
{
    public Plugin(IApplicationPaths paths, IXmlSerializer serializer)
        : base(paths, serializer)
    {
        Instance = this;
    }

    public static Plugin? Instance { get; private set; }

    public override string Name => "Media Scheduler";

    public override string Description => "Play Jellyfin playlists on the TV at a set time.";

    public override Guid Id => Guid.Parse("5b0f6c0e-6f0f-4c55-9a53-2f1c7a1f5d10");

    public IEnumerable<PluginPageInfo> GetPages() =>
    [
        new PluginPageInfo
        {
            Name = "MediaScheduler",
            DisplayName = "Media Scheduler",
            EmbeddedResourcePath = "page.html",
            EnableInMainMenu = true,
            MenuIcon = "schedule",
        },
    ];
}
