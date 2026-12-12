using System.Security.Cryptography;
using MediaBrowser.Common.Configuration;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Model.Entities;

namespace MediaFlux.Jellyfin;

/// <summary>
/// 记录每个 .strm 条目最近一次远程探测时的文件内容指纹。
/// 追加写 TSV，启动后首次使用时加载；内容变化（如洗版改写目标地址）即视为未探测。
/// </summary>
public sealed class StrmProbeLedger(IApplicationPaths paths)
{
    // 旧记录可能把别次探测的媒体流算给当前指纹，升级后按需重新探测。
    private const string Version = "4";
    private const string Unverified = "-";
    private readonly string _path = Path.Combine(paths.PluginConfigurationsPath, "MediaFlux.Jellyfin.strm-probe.tsv");
    private readonly object _gate = new();
    private readonly Dictionary<Guid, ActiveProbes> _active = [];
    private Dictionary<Guid, string>? _entries;
    private int _lines;

    private sealed class ActiveProbes
    {
        public int Count;
        public bool Ambiguous;
    }

    public static bool IsStrm(string? path) => path?.EndsWith(".strm", StringComparison.OrdinalIgnoreCase) == true;

    /// <summary>.strm 原始字节的 SHA256；文件不可读时返回 null，调用方按未探测处理。</summary>
    public static string? Fingerprint(string path) =>
        WithIoFallback<string?>(() => Convert.ToHexString(SHA256.HashData(File.ReadAllBytes(path))), null);

    public bool Matches(Guid id, string fingerprint)
    {
        lock (_gate) return Entries().TryGetValue(id, out var known) && known != Unverified && known == fingerprint;
    }

    public bool Contains(Guid id)
    {
        lock (_gate) return Entries().ContainsKey(id);
    }

    public void Record(Guid id, string fingerprint)
    {
        lock (_gate)
        {
            var entries = Entries();
            if (entries.TryGetValue(id, out var known) && known == fingerprint) return;
            entries[id] = fingerprint;
            Append($"{Version}\t{id:N}\t{fingerprint}");
        }
    }

    public void Forget(Guid id)
    {
        lock (_gate)
        {
            if (_active.TryGetValue(id, out var active)) active.Ambiguous = true;
            if (Entries().Remove(id)) Append($"{Version}\t{id:N}\t");
        }
    }

    internal void Invalidate(Guid id)
    {
        lock (_gate)
        {
            if (_active.TryGetValue(id, out var active)) active.Ambiguous = true;
            if (Entries().ContainsKey(id)) Record(id, Unverified);
        }
    }

    // 播放和后台共享每个条目的在途探测。重叠时保留原生调用，但两轮都失去登记资格。
    internal ProbeAttempt? BeginProbe(BaseItem item, string path, string? fingerprint,
        Func<Guid, IReadOnlyList<MediaStream>> readStreams, CancellationToken? background = null)
    {
        var id = item.Id;
        var reusable = fingerprint is not null && Matches(id, fingerprint) && HasVideoAndAudio(readStreams(id));
        lock (_gate)
        {
            if (_active.TryGetValue(id, out var active)) active.Ambiguous = true;
            else
            {
                if (reusable && item.Path == path && Matches(id, fingerprint!)) return null;
                _active.Add(id, active = new ActiveProbes());
            }
            active.Count++;
            // 原生刷新可能改写媒体流。先撤下旧证据，同时保留此条目可响应后续更新。
            if (Entries().ContainsKey(id)) Record(id, Unverified);
            return new ProbeAttempt(this, id, item, path, fingerprint, item.DateLastRefreshed, background);
        }
    }

    private static bool HasVideoAndAudio(IReadOnlyList<MediaStream> streams) =>
        streams.Any(s => s.Type == MediaStreamType.Video) && streams.Any(s => s.Type == MediaStreamType.Audio);

    internal sealed class ProbeAttempt(StrmProbeLedger ledger, Guid id, BaseItem item, string path,
        string? fingerprint, DateTime refreshedBefore, CancellationToken? background) : IDisposable
    {
        public bool RecordCompletion(Func<Guid, IReadOnlyList<MediaStream>> readStreams, CancellationToken token)
        {
            // 刷新失败时 Jellyfin 保留旧轨道，刷新成功的时间与当前文件指纹都须吻合。
            var refreshed = item.DateLastRefreshed;
            if (fingerprint is null || token.IsCancellationRequested || refreshed <= refreshedBefore
                || item.Path != path || !HasVideoAndAudio(readStreams(id)) || Fingerprint(path) != fingerprint)
                return false;

            lock (ledger._gate)
            {
                if (ledger._active[id].Ambiguous || token.IsCancellationRequested || item.Id != id
                    || item.Path != path || item.DateLastRefreshed != refreshed)
                    return false;
                ledger.Record(id, fingerprint);
                return true;
            }
        }

        public void Dispose()
        {
            lock (ledger._gate)
            {
                var active = ledger._active[id];
                // 首次后台探测失败也要识别后续换源。停机、移除或重叠的探测不补记。
                if (background is { IsCancellationRequested: false } && !active.Ambiguous && !ledger.Contains(id))
                    ledger.Record(id, Unverified);
                if (--active.Count == 0) ledger._active.Remove(id);
            }
        }
    }

    // 完整读完才缓存；读到一半可能遗漏后续墓碑。
    private Dictionary<Guid, string> Entries() =>
        _entries ??= WithIoFallback<Dictionary<Guid, string>?>(Load, null) ?? [];

    private Dictionary<Guid, string> Load()
    {
        var entries = new Dictionary<Guid, string>();
        var lines = 0;
        foreach (var line in File.ReadLines(_path))
        {
            lines++;
            var parts = line.Split('\t');
            if (parts.Length != 3 || parts[0] != Version || !Guid.TryParseExact(parts[1], "N", out var id)) continue;
            if (parts[2].Length == 0) entries.Remove(id);
            else entries[id] = parts[2];
        }
        // 墓碑和覆盖行过多时整体重写，避免文件随播放与删除无限增长。
        _lines = lines > entries.Count * 2 + 1024 ? Rewrite(entries, lines) : lines;
        return entries;
    }

    private void Append(string line) => _lines = WithIoFallback(() =>
    {
        Directory.CreateDirectory(Path.GetDirectoryName(_path)!);
        File.AppendAllText(_path, line + "\n");
        return _lines + 1;
    }, _lines);

    private int Rewrite(Dictionary<Guid, string> entries, int lines) => WithIoFallback(() =>
    {
        var temp = _path + ".tmp";
        File.WriteAllLines(temp, entries.Select(e => $"{Version}\t{e.Key:N}\t{e.Value}"));
        File.Move(temp, _path, overwrite: true);
        return entries.Count;
    }, lines);

    private static T WithIoFallback<T>(Func<T> operation, T fallback)
    {
        try { return operation(); }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException) { return fallback; }
    }
}
