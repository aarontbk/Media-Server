using System.Text;
using System.Text.RegularExpressions;
using MediaBrowser.Common.Api;
using MediaBrowser.Common.Net;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;

namespace Jellyfin.Plugin.MediaScheduler;

/// <summary>
/// Passes the page's requests on to the scheduler, for administrators only. Only the calls the page
/// needs get through: the scheduler's settings hold API keys, and are not among them.
/// </summary>
[ApiController]
[Route("MediaScheduler")]
[Authorize(Policy = Policies.RequiresElevation)]
public partial class SchedulerController(IHttpClientFactory clients) : ControllerBase
{
    private const int MaxBody = 64 * 1024;

    [GeneratedRegex(@"\A(?:
        GET\ (?:health|playlists|schedule|history|tv/status)
        | POST\ (?:schedule|playlists/[A-Za-z0-9-]{1,64}/play-now|schedule/[A-Za-z0-9-]{1,64}/(?:enabled|skip-next|run|stop))
        | DELETE\ schedule/[A-Za-z0-9-]{1,64}
        )\z", RegexOptions.IgnorePatternWhitespace)]
    private static partial Regex Allowed();

    [AcceptVerbs("GET", "POST", "DELETE", Route = "Api/{**path}")]
    public async Task<IActionResult> Forward(string path, CancellationToken cancellationToken)
    {
        if (!Allowed().IsMatch($"{Request.Method} {path}"))
        {
            return NotFound(new { detail = "Unknown request" });
        }

        var address = Plugin.Instance?.Configuration.SchedulerUrl.Trim().TrimEnd('/');
        if (!Uri.TryCreate(address, UriKind.Absolute, out var root) || (root.Scheme != "http" && root.Scheme != "https"))
        {
            return Unavailable("Enter the address of the Media Scheduler under Connection.");
        }

        using var message = new HttpRequestMessage(new HttpMethod(Request.Method), $"{address}/api/{path}");
        if (Request.ContentLength > MaxBody)
        {
            return StatusCode(StatusCodes.Status413PayloadTooLarge);
        }

        if (Request.ContentLength > 0)
        {
            using var reader = new StreamReader(Request.Body);
            var body = await reader.ReadToEndAsync(cancellationToken).ConfigureAwait(false);
            message.Content = new StringContent(body, Encoding.UTF8, "application/json");
        }

        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(TimeSpan.FromSeconds(40));
        try
        {
            using var answer = await clients.CreateClient(NamedClient.Default).SendAsync(message, timeout.Token).ConfigureAwait(false);
            var text = await answer.Content.ReadAsStringAsync(timeout.Token).ConfigureAwait(false);
            if (answer.StatusCode == System.Net.HttpStatusCode.NoContent)
            {
                return NoContent();
            }

            return new ContentResult { StatusCode = (int)answer.StatusCode, Content = text, ContentType = "application/json" };
        }
        catch (HttpRequestException)
        {
            return Unavailable($"The Media Scheduler does not answer at {address}. Check that it is running.");
        }
        catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
        {
            return Unavailable("The Media Scheduler took too long to answer.");
        }
    }

    private ObjectResult Unavailable(string detail) => StatusCode(StatusCodes.Status502BadGateway, new { detail });
}
