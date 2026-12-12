using System.Threading.Channels;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Providers;
using MediaBrowser.Model.IO;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;

namespace MediaFlux.Jellyfin;

/// <summary>
/// 新入库或目标地址已变化的 .strm 在后台串行预探测一次，使首播也不必等远程探测。
/// 只处理入库/变更事件，不补探存量；每次之间留间隔，避免集中请求网盘直链。
/// </summary>
public sealed class StrmPreProbeService(
    ILibraryManager library, IFileSystem fileSystem, IMediaSourceManager mediaSources,
    StrmProbeLedger ledger, ILogger<StrmPreProbeService> logger) : IHostedService, IDisposable
{
    private readonly Channel<Guid> _queue = Channel.CreateUnbounded<Guid>();
    private readonly Dictionary<Guid, (string? Fingerprint, long Revision)> _pending = new();
    private readonly CancellationTokenSource _stop = new();
    private Task _worker = Task.CompletedTask;

    /// <summary>入库扫描自身也会刷新新条目；先等它落盘，避免两次刷新互相覆盖媒体流。</summary>
    public TimeSpan SettleDelay { get; init; } = TimeSpan.FromSeconds(5);
    public TimeSpan Gap { get; init; } = TimeSpan.FromSeconds(1);

    /// <summary>重建媒体库等批量入库时不集中请求网盘直链；超出部分留到首次播放时由 Jellyfin 探测。</summary>
    public int MaxPending { get; init; } = 200;

    public Task StartAsync(CancellationToken cancellationToken)
    {
        library.ItemAdded += OnItemAdded;
        library.ItemUpdated += OnItemUpdated;
        library.ItemRemoved += OnItemRemoved;
        _worker = Task.Run(() => WorkAsync(_stop.Token), CancellationToken.None);
        return Task.CompletedTask;
    }

    public async Task StopAsync(CancellationToken cancellationToken)
    {
        library.ItemAdded -= OnItemAdded;
        library.ItemUpdated -= OnItemUpdated;
        library.ItemRemoved -= OnItemRemoved;
        await _stop.CancelAsync().ConfigureAwait(false);
        await Task.WhenAny(_worker, Task.Delay(Timeout.Infinite, cancellationToken)).ConfigureAwait(false);
    }

    public void Dispose() => _stop.Dispose();

    private static bool IsStrmVideo(BaseItem item) => item is Video && StrmProbeLedger.IsStrm(item.Path);

    private void OnItemAdded(object? sender, ItemChangeEventArgs e) => RequestProbe(e.Item, added: true);

    private void OnItemUpdated(object? sender, ItemChangeEventArgs e) => RequestProbe(e.Item, added: false);

    private void OnItemRemoved(object? sender, ItemChangeEventArgs e) => ledger.Forget(e.Item.Id);

    private void RequestProbe(BaseItem item, bool added)
    {
        if (!StrmProbeMediaSourceManager.Enabled || !IsStrmVideo(item)) return;
        lock (_pending)
        {
            var alreadyPending = _pending.TryGetValue(item.Id, out var pending);
            // 未探测的存量条目不补探；新入库条目在第一次完成前也能接收后续换源。
            if (!alreadyPending && (_pending.Count >= MaxPending || (!added && !ledger.Contains(item.Id)))) return;
            var fingerprint = StrmProbeLedger.Fingerprint(item.Path);
            if (alreadyPending)
            {
                if (fingerprint is not null && fingerprint != pending.Fingerprint)
                {
                    // 即使下一次更新回到起始指纹，在途探测也可能已经读到中间片源。
                    ledger.Invalidate(item.Id);
                    _pending[item.Id] = (fingerprint, pending.Revision + 1);
                }
                return;
            }
            if (!added)
            {
                if (fingerprint is null || ledger.Matches(item.Id, fingerprint)) return;
                ledger.Invalidate(item.Id);
            }
            _pending.Add(item.Id, (fingerprint, 0));
            _queue.Writer.TryWrite(item.Id);
        }
    }

    private async Task WorkAsync(CancellationToken token)
    {
        try
        {
            await foreach (var id in _queue.Reader.ReadAllAsync(token).ConfigureAwait(false))
            {
                await Task.Delay(SettleDelay, token).ConfigureAwait(false);
                while (library.IsScanRunning) await Task.Delay(SettleDelay, token).ConfigureAwait(false);
                long revision;
                lock (_pending) revision = _pending[id].Revision;
                try
                {
                    // 自身刷新也会触发 ItemUpdated，探测结束前保持占位，避免失败后循环入队。
                    if (!StrmProbeMediaSourceManager.Enabled || !await ProbeAsync(id, token).ConfigureAwait(false)) continue;
                }
                finally
                {
                    lock (_pending)
                    {
                        // 在途发生过换源时保留名额，只排一次，下一轮从文件读取最终目标。
                        if (!token.IsCancellationRequested && _pending[id].Revision != revision)
                            _queue.Writer.TryWrite(id);
                        else
                            _pending.Remove(id);
                    }
                }
                await Task.Delay(Gap, token).ConfigureAwait(false);
            }
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested)
        {
        }
    }

    /// <summary>与 Jellyfin 播放前的探测参数一致；返回是否实际发起了远程探测。</summary>
    public async Task<bool> ProbeAsync(Guid id, CancellationToken token)
    {
        try
        {
            if (library.GetItemById(id) is not Video { Path: { } path } item || !StrmProbeLedger.IsStrm(path)
                || StrmProbeLedger.Fingerprint(path) is not { } fingerprint)
                return false;
            CancellationToken? background;
            lock (_pending) background = _pending.ContainsKey(id) ? token : null;
            using var probe = ledger.BeginProbe(item, path, fingerprint, mediaSources.GetMediaStreams, background);
            if (probe is null) return false;
            await item.RefreshMetadata(
                new MetadataRefreshOptions(new DirectoryService(fileSystem))
                {
                    EnableRemoteContentProbe = true,
                    MetadataRefreshMode = MetadataRefreshMode.FullRefresh,
                },
                token).ConfigureAwait(false);
            if (!probe.RecordCompletion(mediaSources.GetMediaStreams, token))
                logger.LogWarning("STRM 起播加速：未能确认本轮预探测与当前片源一致 {Item}", id);
        }
        catch (Exception e) when (e is not OperationCanceledException || !token.IsCancellationRequested)
        {
            // 条目读取或提供方失败只结束本项；服务停机取消才终止整个 worker。
            logger.LogWarning(e, "STRM 起播加速：预探测失败 {Item}", id);
        }
        return true;
    }
}
