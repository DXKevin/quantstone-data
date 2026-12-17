import { type FormEvent, type ReactNode, useCallback, useEffect, useState } from "react";
import { api, type CollectionSchedule, type CollectionScheduleInput, type DatasetSummary } from "./api";

const weekdays = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
const jobLabels: Record<string, string> = {
  created: "已创建", queued: "排队中", running: "采集中", cancelling: "取消中",
  cancelled: "已取消", succeeded: "已发布", failed: "执行失败", review_failed: "审核异常",
  review_passed: "审核通过",
};
const defaults = (datasetId = ""): CollectionScheduleInput => ({
  dataset_id: datasetId, enabled: true, frequency: "daily", time_of_day: "18:00",
  weekdays: [0, 1, 2, 3, 4], day_of_month: 1, end_date_offset_days: 0,
});
function formatTime(value: string | null): string {
  return value ? new Date(value).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }) : "—";
}
function describe(item: CollectionSchedule): string {
  const period = item.frequency === "daily" ? "每天" : item.frequency === "weekly"
    ? item.weekdays.map((day) => weekdays[day]).join("、") : `每月 ${item.day_of_month} 日`;
  return `${period} ${item.time_of_day}`;
}

export default function CollectionSchedules({ datasets, navigation, requestedDatasetId, onRequestHandled, onOpenJob }: {
  datasets: DatasetSummary[]; navigation: ReactNode; requestedDatasetId: string | null;
  onRequestHandled: () => void; onOpenJob: (id: string) => void;
}) {
  const [items, setItems] = useState<CollectionSchedule[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [draft, setDraft] = useState<CollectionScheduleInput | null>(null);
  const [editingId, setEditingId] = useState<string | undefined>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);
  const [initialRequired, setInitialRequired] = useState<boolean | null>(null);
  const eligible = datasets.filter((dataset) => dataset.status === "active"
    && dataset.collection_bindings.some((binding) => binding.purpose === "incremental"));
  const selected = datasets.find((dataset) => dataset.id === draft?.dataset_id);
  const refresh = useCallback(async () => {
    const result = await api.listSchedules();
    setItems(result);
    setLoaded(true);
  }, []);
  useEffect(() => {
    let active = true;
    const load = () => { void refresh().catch((reason: Error) => { if (active) setError(reason.message); }); };
    load();
    const timer = window.setInterval(load, 10000);
    return () => { active = false; window.clearInterval(timer); };
  }, [refresh]);
  useEffect(() => {
    if (!loaded || !requestedDatasetId) return;
    const existing = items.find((item) => item.output_dataset_ids.includes(requestedDatasetId));
    setEditingId(existing?.id);
    setDraft(existing ? { ...existing } : defaults(requestedDatasetId));
    onRequestHandled();
  }, [loaded, requestedDatasetId, items, onRequestHandled]);
  useEffect(() => {
    let active = true;
    setInitialRequired(null);
    if (draft?.dataset_id) {
      void api.getCollectionReadiness(draft.dataset_id).then((result) => {
        if (active) setInitialRequired(result.initial_required);
      }).catch((reason: Error) => { if (active) setError(reason.message); });
    }
    return () => { active = false; };
  }, [draft?.dataset_id]);
  async function action(operation: () => Promise<unknown>) {
    setBusy(true); setError(null);
    try { await operation(); await refresh(); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "操作失败"); }
    finally { setBusy(false); }
  }
  function save(event: FormEvent) {
    event.preventDefault();
    if (!draft) return;
    void action(async () => {
      await api.saveSchedule(draft, editingId);
      setDraft(null);
    });
  }
  return (
    <div className="page schedules-page">
      <header className="page-header compact">
        <div><h1>定时任务</h1><p className="subtitle">自动创建增量采集任务，审核通过后发布。所有时间均为北京时间。</p></div>
        <div className="header-actions">
          <button className="secondary-button" disabled={busy} onClick={() => void action(refresh)}>刷新</button>
          <button className="primary-button" disabled={busy || !eligible.length} onClick={() => {
            setDraft(defaults(eligible[0]?.id)); setEditingId(undefined); setError(null);
          }}>新增定时任务</button>
        </div>
      </header>
      {navigation}
      {error && <div className="form-error" role="alert">{error}</div>}
      {draft && <form className="panel schedule-editor" onSubmit={save}>
        <h2>{editingId ? "修改定时任务" : "新增定时任务"}</h2>
        <div className="schedule-fields">
          <label>数据集<select required disabled={!!editingId || busy} value={draft.dataset_id} onChange={(event) => {
            setDraft({ ...draft, dataset_id: event.target.value, end_date_offset_days: 0 });
          }}>{eligible.map((dataset) => <option key={dataset.id} value={dataset.id}>{dataset.display_name} · {dataset.id}</option>)}</select></label>
          <label>执行周期<select value={draft.frequency} disabled={busy} onChange={(event) => setDraft({ ...draft, frequency: event.target.value as CollectionScheduleInput["frequency"] })}>
            <option value="daily">每天</option><option value="weekly">每周指定星期</option><option value="monthly">每月</option>
          </select></label>
          <label>执行时间（北京时间）<input type="time" required disabled={busy} value={draft.time_of_day} onChange={(event) => setDraft({ ...draft, time_of_day: event.target.value })} /></label>
          {draft.frequency === "monthly" && <label>每月日期<input type="number" min={1} max={31} required disabled={busy} value={draft.day_of_month} onChange={(event) => setDraft({ ...draft, day_of_month: Number(event.target.value) })} /><small>不足该日期的月份按月末执行。</small></label>}
          {selected?.storage_policy?.logical_partition_field && <label>采集截止日期<select disabled={busy} value={draft.end_date_offset_days} onChange={(event) => setDraft({ ...draft, end_date_offset_days: Number(event.target.value) })}>
            <option value={0}>截至触发当天</option><option value={1}>截至触发前一天</option>
            {draft.end_date_offset_days > 1 && <option value={draft.end_date_offset_days}>截至 {draft.end_date_offset_days} 天前</option>}
          </select></label>}
        </div>
        {draft.frequency === "weekly" && <div className="schedule-weekdays">{weekdays.map((label, index) => <label key={index}><input type="checkbox" disabled={busy} checked={draft.weekdays.includes(index)} onChange={(event) => setDraft({ ...draft, weekdays: event.target.checked ? [...draft.weekdays, index].sort() : draft.weekdays.filter((day) => day !== index) })} />{label}</label>)}</div>}
        <p className="subtitle">日期分区按交易日历采集，快照按契约刷新；请根据供应商的数据更新时间设置。服务停机错过的触发合并为一次，已有任务执行时跳过。</p>
        {initialRequired === true && <p className="form-error">请先完成该数据集的首次采集并发布，再配置定时更新。</p>}
        <div className="header-actions">
          <label className="schedule-enabled"><input type="checkbox" disabled={busy} checked={draft.enabled} onChange={(event) => setDraft({ ...draft, enabled: event.target.checked })} />启用定时任务</label>
          <button type="button" className="secondary-button" disabled={busy} onClick={() => setDraft(null)}>取消</button>
          <button className="primary-button" disabled={busy || initialRequired !== false || (draft.frequency === "weekly" && !draft.weekdays.length)}>{busy ? "保存中…" : "保存"}</button>
        </div>
      </form>}
      <section className="panel schedule-list">
        <div className="card-title"><h2>定时计划 · {items.length}</h2></div>
        {!loaded ? <p>正在读取…</p> : !items.length ? <p>尚未配置定时任务。新增后会在下一个设定时间自动执行。</p> : <div className="schedule-table-wrap"><table>
          <thead><tr><th>数据集</th><th>执行计划</th><th>下次触发</th><th>最近触发 / 任务</th><th>操作</th></tr></thead>
          <tbody>{items.map((item) => <tr key={item.id}>
            <td>{item.output_dataset_ids.map((id) => <div key={id}><strong>{datasets.find((dataset) => dataset.id === id)?.display_name || id}</strong><code>{id}</code></div>)}{item.output_dataset_ids.length > 1 && <small>联合更新</small>}</td>
            <td>{describe(item)}<small>{item.enabled ? "已启用" : "已暂停"}</small>{item.end_date_offset_days > 0 && <small>截至触发前 {item.end_date_offset_days} 天</small>}</td>
            <td>{formatTime(item.next_run_at)}</td>
            <td>
              <div className="schedule-last-run">
                <span className="schedule-trigger-time">{formatTime(item.last_triggered_at)}</span>
                {item.last_job_id && <div className="schedule-last-job">
                  <span className={`status schedule-job-status schedule-job-status-${item.last_job_status || "missing"}`}>
                    <i aria-hidden="true" />{jobLabels[item.last_job_status || ""] || "记录已删除"}
                  </span>
                  {item.last_job_status && <button className="schedule-job-link" onClick={() => onOpenJob(item.last_job_id!)}>查看任务</button>}
                </div>}
                {item.last_message && <small className="schedule-error">{item.last_message}</small>}
                {item.last_job_error && <small className="schedule-error">{item.last_job_error}</small>}
              </div>
            </td>
            <td><div className="schedule-actions">
              <button className="secondary-button" disabled={busy} onClick={() => { setEditingId(item.id); setDraft({ ...item }); setError(null); }}>修改</button>
              <button className="secondary-button" disabled={busy} onClick={() => void action(() => api.toggleSchedule(item.id, !item.enabled))}>{item.enabled ? "暂停" : "启用"}</button>
              <button className="secondary-button" disabled={busy} onClick={() => setConfirmDelete(item.id)}>删除</button>
            </div>{confirmDelete === item.id && <div className="schedule-delete"><p>删除计划后不再触发，已有采集记录保留。</p><button className="danger-button" disabled={busy} onClick={() => void action(async () => { await api.deleteSchedule(item.id); setConfirmDelete(null); if (editingId === item.id) setDraft(null); })}>确认删除计划</button><button className="ghost-button" disabled={busy} onClick={() => setConfirmDelete(null)}>取消</button></div>}</td>
          </tr>)}</tbody>
        </table></div>}
      </section>
    </div>
  );
}
