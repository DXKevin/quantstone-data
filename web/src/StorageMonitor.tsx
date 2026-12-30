import { useEffect, useState } from "react";
import { ChevronDown, ChevronUp, HardDrive } from "lucide-react";
import { api, type StorageIO } from "./api";
import "./storageMonitor.css";

const speed = (n?: number | null) => n == null ? "—" : n.toFixed(n >= 100 ? 1 : 2);
const capacity = (bytes: number) => (bytes / 2 ** 40).toFixed(2);
const colors = ["#087a54", "#346dc2", "#b66919"];

function Trend({ points, minutes }: { points: StorageIO["points"]; minutes: number }) {
  const max = Math.max(1, ...points.map(p => Math.max(p[1] ?? 0, p[2] ?? 0)));
  const scale = Math.ceil(max / (max > 10 ? 10 : 1)) * (max > 10 ? 10 : 1);
  const paths = ([1, 2, 3] as const).map(i => {
    let last = Infinity;
    return points.map(p => {
      const value = p[i];
      if (value == null) { last = Infinity; return ""; }
      const cmd = last - p[0] > 2.5 ? "M" : "L";
      last = p[0];
      return cmd + (1000 - p[0] * 1000 / (minutes * 60)).toFixed(1) + " " +
        (100 - value * 100 / (i === 3 ? 100 : scale)).toFixed(1);
    }).join("");
  });
  return <div className="io-trend">
    <span>{scale} MB/s</span><span>100%</span>
    <svg viewBox="0 -2 1000 104" preserveAspectRatio="none" role="img" aria-label="读取、写入和繁忙度趋势">
      {[0, 25, 50, 75, 100].map(y => <path key={y} d={`M0 ${y}H1000`} stroke="#e6ebe8" />)}
      {paths.map((d, i) => <path key={i} d={d} fill="none" vectorEffect="non-scaling-stroke"
        stroke={colors[i]} strokeWidth={1.8} strokeDasharray={i === 2 ? "5 3" : undefined} />)}
    </svg>
    <span>{minutes} 分钟前</span><span>现在</span>
  </div>;
}

export default function StorageMonitor() {
  const [expanded, setExpanded] = useState(() => localStorage.getItem("qs-storage-expanded") === "1");
  const [minutes, setMinutes] = useState(1);
  const [disk, setDisk] = useState("");
  const [data, setData] = useState<StorageIO>();
  const [error, setError] = useState(false);
  useEffect(() => {
    let timer: number;
    let controller: AbortController | undefined;
    async function poll() {
      window.clearTimeout(timer);
      controller?.abort();
      if (document.hidden) return;
      controller = new AbortController();
      const { signal } = controller;
      try {
        const next = await api.storageIO(expanded ? minutes : 1, expanded ? disk : "", signal);
        if (!signal.aborted) { setData(next); setError(false); }
      } catch {
        if (!signal.aborted) setError(true);
      } finally {
        if (!signal.aborted) timer = window.setTimeout(poll, expanded ? 1000 : 30000);
      }
    }
    setData(undefined);
    void poll();
    document.addEventListener("visibilitychange", poll);
    return () => {
      controller?.abort();
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", poll);
    };
  }, [minutes, disk, expanded]);

  const entries = Object.entries(data?.disks ?? {});
  const online = entries.filter(([, d]) => d.online);
  const free = online.reduce((n, [, d]) => n + (d.free ?? 0), 0);
  const total = online.reduce((n, [, d]) => n + (d.total ?? 0), 0);
  const last = data?.points.at(-1);
  const unavailable = error || (data && !entries.length);
  return <section className="panel io-panel">
    <div className="io-header">
      <h2><HardDrive size={17}/> 正式数据盘</h2>
      {!unavailable && data && <small>{online.length}/{entries.length} 在线 · 可用 {capacity(free)} / {capacity(total)} TiB</small>}
      {!expanded && unavailable && <small>监控暂不可用</small>}
      <div className="io-controls">
        {expanded && <>
        <select aria-label="选择趋势磁盘" value={disk} onChange={e => setDisk(e.target.value)}>
          <option value="">全部磁盘</option>
          {entries.map(([name]) => <option key={name} value={name}>{name.toUpperCase()}</option>)}
        </select>
        {[1, 5, 30].map(n => <button key={n} aria-pressed={minutes === n} onClick={() => setMinutes(n)}>{n} 分钟</button>)}
        </>}
        <button type="button" className="io-toggle" aria-expanded={expanded}
          aria-controls="storage-details" onClick={() => {
            setExpanded(!expanded);
            localStorage.setItem("qs-storage-expanded", expanded ? "0" : "1");
          }}>
          {expanded ? <>收起 <ChevronUp size={15}/></> : <>展开监控 <ChevronDown size={15}/></>}
        </button>
      </div>
    </div>
    <div id="storage-details" hidden={!expanded}>
    {expanded && (unavailable ? <p>磁盘监控暂不可用，正在重试。</p> : !data ? <p>正在读取磁盘信息…</p> : <>
      <div className="io-legend">
        <span style={{color: colors[0]}}>读取 <b>{speed(last?.[1])}</b> MB/s</span>
        <span style={{color: colors[1]}}>写入 <b>{speed(last?.[2])}</b> MB/s</span>
        <span style={{color: colors[2]}}>{disk ? "繁忙度" : "最高繁忙度"} <b>{last?.[3] ?? "—"}</b> %</span>
        <small>{online.length < entries.length ? "部分磁盘离线" : last?.[1] == null ? "等待采样" : "每秒采样"} · {new Date(data.timestamp! * 1000).toLocaleTimeString("zh-CN")}</small>
      </div>
      <Trend points={data.points} minutes={minutes}/>
      <div className="io-scroll"><table>
        <thead><tr>{["物理盘", "已用", "可用 / 总量 TiB", "读 MB/s", "写 MB/s", "繁忙度", "IOPS", "响应 ms", "队列"].map(s => <th key={s}>{s}</th>)}</tr></thead>
        <tbody>{entries.map(([name, d]) => {
          const m = d.metrics;
          const used = d.total ? Math.round(100 * (1 - d.free! / d.total)) : 0;
          return <tr key={name} className={disk === name ? "io-selected" : ""}>
            <td><button aria-pressed={disk === name} onClick={() => setDisk(disk === name ? "" : name)}>{name.toUpperCase()} <small>{d.device}</small></button></td>
            {!d.online ? <td colSpan={8}>离线或无法读取</td> : <>
              <td><meter min={0} max={100} value={used} /> {used}%</td>
              <td>{capacity(d.free!)} / {capacity(d.total!)}</td>
              <td>{speed(m?.read)}</td><td>{speed(m?.write)}</td><td>{m ? m.busy + "%" : "—"}</td>
              <td>{m?.iops ?? "—"}</td><td>{m?.latency ?? "—"}</td><td>{m?.queue ?? "—"}</td>
            </>}
          </tr>;
        })}</tbody>
      </table></div>
      <p>统计整盘所有进程的读写，含回测和归档。点击盘名查看单盘趋势，虚线表示繁忙度。历史保留 30 分钟，服务重启后重新采样。</p>
    </>)}
    </div>
  </section>;
}
