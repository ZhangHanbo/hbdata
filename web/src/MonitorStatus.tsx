import type { Snapshot } from "./monitorModel";
import { when } from "./format";

// Historical dates describe stored rounds only. Transient previews never advance the queue.
export function MonitorStatus({ data }: { data: Snapshot }) {
  const dropped = data.evict_next ?? 0;
  return (
    <div className="obs-retention" aria-live="polite">
      {data.saved === false && (
        <strong role="status">
          本次刷新{data.observed_at ? " " + when(data.observed_at) : ""} · 未保存。
          用量和预警以本次读数为准，趋势沿用已保存记录。
        </strong>
      )}
      {data.history_limit != null && (
        <span>
          已保存 {data.sample_count} 轮 · 每台主机保留最近 {data.history_limit} 轮
          {dropped > 0 && (
            <> · 下次保存成功将移除最早 {dropped} 轮统计
              {data.oldest_at && <>（{when(data.oldest_at)}
                {dropped > 1 && data.evict_through && <> 至 {when(data.evict_through)}</>}）</>}
            </>
          )}
        </span>
      )}
      {data.compact && (
        <span>{data.saved === false
          ? "本次仅展示临时摘要，未保存的目录明细不可重读。"
          : "已加载摘要，打开项目时再读取历史和目录明细。"}</span>
      )}
    </div>
  );
}
