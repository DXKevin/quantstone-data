/** 页面级内存缓存：旧结果持续可见，同一资源的在途请求合并。 */
export type ResourceState<T> = {
  data: T | undefined;
  loading: boolean;
  error: string | null;
  updatedAt: number;
};

export function createOverviewResource<T>() {
  let state: ResourceState<T> = { data: undefined, loading: false, error: null, updatedAt: 0 };
  let inFlight: Promise<void> | null = null;
  let lastAttempt = 0;
  const listeners = new Set<() => void>();
  function publish(next: ResourceState<T>) {
    state = next;
    listeners.forEach((listener) => listener());
  }
  return {
    getSnapshot: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    load(fetcher: () => Promise<T>, force = false): Promise<void> {
      if (inFlight) return inFlight;
      // 返回页面/窗口聚焦可能紧挨着触发，避免重复请求；手动刷新不受此限制。
      if (!force && lastAttempt && Date.now() - lastAttempt < 5000) return Promise.resolve();
      lastAttempt = Date.now();
      inFlight = Promise.resolve().then(fetcher).then(
        (data) => { publish({ data, loading: false, error: null, updatedAt: Date.now() }); },
        (reason: unknown) => {
          publish({ ...state, loading: false, error: reason instanceof Error ? reason.message : "加载失败" });
        },
      ).finally(() => { inFlight = null; });
      publish({ ...state, loading: true, error: null });
      return inFlight;
    },
  };
}
