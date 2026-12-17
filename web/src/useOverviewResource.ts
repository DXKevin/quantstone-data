import { useCallback, useEffect, useSyncExternalStore } from "react";
import { createOverviewResource } from "./overviewResource";

// 仅用于首页的固定资源及三个热力图范围，不缓存行数据或下载结果。
const resources = new Map<string, ReturnType<typeof createOverviewResource<unknown>>>();

export function useOverviewResource<T>(key: string, fetcher: (signal: AbortSignal) => Promise<T>) {
  let resource = resources.get(key);
  if (!resource) {
    resource = createOverviewResource<unknown>();
    resources.set(key, resource);
  }
  const entry = resource;
  const state = useSyncExternalStore(entry.subscribe, entry.getSnapshot);
  const refresh = useCallback(() => entry.load(fetcher, true), [entry, fetcher]);

  useEffect(() => {
    const update = () => {
      if (document.visibilityState === "visible") void entry.load(fetcher);
    };
    update();
    const timer = window.setInterval(update, 30_000);
    document.addEventListener("visibilitychange", update);
    window.addEventListener("focus", update);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", update);
      window.removeEventListener("focus", update);
    };
  }, [entry, fetcher]);

  return { ...state, data: state.data as T | undefined, refresh };
}
