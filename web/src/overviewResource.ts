/** 页面级内存缓存：旧结果持续可见，同一资源的在途请求合并。 */
export type ResourceState<T> = {
  data: T | undefined;
  loading: boolean;
  error: string | null;
  updatedAt: number;
};

export function createOverviewResource<T>(timeoutMs = 20_000) {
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
    load(fetcher: (signal: AbortSignal) => Promise<T>, force = false): Promise<void> {
      if (inFlight) return inFlight;
      // 返回页面/窗口聚焦可能紧挨着触发，避免重复请求；手动刷新不受此限制。
      if (!force && lastAttempt && Date.now() - lastAttempt < 5000) return Promise.resolve();
      lastAttempt = Date.now();
      const controller = new AbortController();
      let timeout: ReturnType<typeof setTimeout>;
      const deadline = new Promise<never>((_, reject) => {
        timeout = setTimeout(() => {
          reject(new Error("概览请求超时，稍后自动重试，也可手动刷新"));
          controller.abort();
        }, timeoutMs);
      });
      // 即使请求方未响应 abort，也必须释放在途状态；迟到结果不再写入缓存。
      inFlight = Promise.race([
        Promise.resolve().then(() => fetcher(controller.signal)),
        deadline,
      ]).then(
        (data) => { publish({ data, loading: false, error: null, updatedAt: Date.now() }); },
        (reason: unknown) => {
          publish({ ...state, loading: false, error: reason instanceof Error ? reason.message : "加载失败" });
        },
      ).finally(() => { clearTimeout(timeout); inFlight = null; });
      publish({ ...state, loading: true, error: null });
      return inFlight;
    },
  };
}
