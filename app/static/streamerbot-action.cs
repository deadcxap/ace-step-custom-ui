using System;
using System.Globalization;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using Newtonsoft.Json;

public class CPHInline
{
    private const string Command = "!песня";
    private static readonly HttpClient Client = new HttpClient(new HttpClientHandler
    {
        AllowAutoRedirect = false,
        UseCookies = false
    }) { Timeout = TimeSpan.FromSeconds(5) };

    public bool Execute()
    {
        string description = Argument("musicgenDescription");
        string text = Argument("musicgenText", "message", "rawInput");
        bool commandTriggered = string.Equals(Argument("command"), Command, StringComparison.OrdinalIgnoreCase);
        if (description != null || commandTriggered)
        {
            text = Command + " " + (description ?? Argument("rawInput") ?? "");
        }
        if (text == null || !Regex.IsMatch(text, @"^!песня(?:\s|$)", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant))
        {
            return true;
        }
        if (text.Trim().Length == Command.Length)
        {
            CPH.LogWarn("MusicGen: используйте !песня <описание трека>.");
            return false;
        }

        string address = CPH.GetGlobalVar<string>("musicgenEndpoint", true);
        string key = CPH.GetGlobalVar<string>("musicgenKey", true);
        if (!Uri.TryCreate(address, UriKind.Absolute, out Uri endpoint) ||
            (endpoint.Scheme != Uri.UriSchemeHttps && !(endpoint.Scheme == Uri.UriSchemeHttp && endpoint.IsLoopback)) ||
            endpoint.AbsolutePath != "/api/integrations/streamerbot/events" ||
            !string.IsNullOrEmpty(endpoint.UserInfo) || !string.IsNullOrEmpty(endpoint.Query) ||
            !string.IsNullOrEmpty(endpoint.Fragment) || !Regex.IsMatch(key ?? "", @"\A[A-Za-z0-9_-]{43}\z"))
        {
            CPH.LogWarn("MusicGen: проверьте глобальные переменные musicgenEndpoint и musicgenKey.");
            return false;
        }

        string amount = Argument("musicgenAmount", "amount*", "amount", "daAmount");
        string currency = Argument("musicgenCurrency", "currency", "daCurrency");
        string kind = Argument("musicgenEventType");
        if (kind == null)
        {
            kind = commandTriggered ? "chat" : (amount != null ? "donation" : "custom");
        }
        string data = JsonConvert.SerializeObject(new
        {
            event_id = Argument("musicgenEventId", "donationId", "messageId") ?? Guid.NewGuid().ToString("N"),
            event_type = kind,
            source = Argument("musicgenSource", "service", "platform") ?? "Streamer.bot",
            text,
            author = Argument("musicgenAuthor", "userName", "user", "donorName", "daName"),
            amount = Regex.IsMatch(amount ?? "", @"\A[0-9]{1,14}([.,][0-9]{1,6})?\z") ? amount : null,
            currency = Regex.IsMatch(currency ?? "", @"\A[A-Za-z]{3}\z") ? currency : null
        });

        for (int attempt = 0; attempt < 2; attempt++)
        {
            try
            {
                using (var request = new HttpRequestMessage(HttpMethod.Post, endpoint))
                {
                    request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", key);
                    request.Content = new StringContent(data, Encoding.UTF8, "application/json");
                    using (var response = Client.SendAsync(request).GetAwaiter().GetResult())
                    {
                        if (response.IsSuccessStatusCode)
                        {
                            return true;
                        }
                        int status = (int)response.StatusCode;
                        if (attempt > 0 || (status != 408 && status < 500))
                        {
                            CPH.LogWarn("MusicGen: панель отклонила отправку (HTTP " + status + ").");
                            return false;
                        }
                    }
                }
            }
            catch (Exception error) when (error is HttpRequestException || error is TaskCanceledException)
            {
                if (attempt > 0)
                {
                    CPH.LogWarn("MusicGen: панель недоступна.");
                    return false;
                }
            }
            Thread.Sleep(500);
        }
        return false;
    }

    private string Argument(params string[] names)
    {
        foreach (string name in names)
        {
            if (CPH.TryGetArg(name, out object value))
            {
                string text = Convert.ToString(value, CultureInfo.InvariantCulture);
                if (!string.IsNullOrWhiteSpace(text))
                {
                    return text.Trim();
                }
            }
        }
        return null;
    }
}
