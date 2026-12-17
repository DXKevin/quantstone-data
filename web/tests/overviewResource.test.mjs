import assert from 'node:assert/strict';
import test from 'node:test';
import { createOverviewResource } from '../src/overviewResource.ts';

function deferred() {
  let resolve, reject;
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail; });
  return { promise, resolve, reject };
}

test('cached data stays visible during refresh; concurrent triggers share one request', async () => {
  const resource = createOverviewResource();
  await resource.load(async () => ['old'], true);
  const request = deferred();
  let calls = 0;
  const fetcher = () => { calls++; return request.promise; };
  const first = resource.load(fetcher, true);
  const second = resource.load(fetcher, true);
  assert.equal(first, second);
  assert.deepEqual(resource.getSnapshot().data, ['old']);
  assert.equal(resource.getSnapshot().loading, true);
  await Promise.resolve();
  assert.equal(calls, 1);
  request.resolve(['new']);
  await first;
  assert.deepEqual(resource.getSnapshot().data, ['new']);
  assert.equal(resource.getSnapshot().loading, false);
});

test('failed refresh retains last success and later retry recovers', async () => {
  const resource = createOverviewResource();
  await resource.load(async () => ['old'], true);
  const updatedAt = resource.getSnapshot().updatedAt;
  await resource.load(async () => { throw Error('offline'); }, true);
  assert.deepEqual(resource.getSnapshot(), {
    data: ['old'], error: 'offline', loading: false, updatedAt,
  });
  await resource.load(async () => ['recovered'], true);
  assert.equal(resource.getSnapshot().error, null);
  assert.deepEqual(resource.getSnapshot().data, ['recovered']);
});

test('separate range resources cannot overwrite each other on out-of-order responses', async () => {
  const oldRange = createOverviewResource();
  const newRange = createOverviewResource();
  const slow = deferred();
  const pending = oldRange.load(() => slow.promise, true);
  await newRange.load(async () => ['30 days'], true);
  slow.resolve(['90 days']);
  await pending;
  assert.deepEqual(newRange.getSnapshot().data, ['30 days']);
  assert.deepEqual(oldRange.getSnapshot().data, ['90 days']);
});

test('focus bursts are throttled but explicit refresh bypasses throttle', async () => {
  const resource = createOverviewResource();
  let calls = 0;
  const fetcher = async () => ++calls;
  await resource.load(fetcher);
  await resource.load(fetcher);
  assert.equal(calls, 1);
  await resource.load(fetcher, true);
  assert.equal(calls, 2);
});

test('subscribers are removed on leaving page and sync errors are handled', async () => {
  const resource = createOverviewResource();
  let changes = 0;
  const unsubscribe = resource.subscribe(() => changes++);
  await resource.load(() => { throw Error('sync failure'); }, true);
  assert.equal(resource.getSnapshot().error, 'sync failure');
  assert.equal(changes, 2);
  unsubscribe();
  await resource.load(async () => [], true);
  assert.equal(changes, 2);
});

test('hung initial request times out, aborts transport and permits retry', async () => {
  const resource = createOverviewResource(10);
  let signal;
  await resource.load((value) => {
    signal = value;
    return new Promise(() => {});
  }, true);
  assert.equal(signal.aborted, true);
  assert.equal(resource.getSnapshot().loading, false);
  assert.match(resource.getSnapshot().error, /超时/);
  assert.equal(resource.getSnapshot().data, undefined);
  await resource.load(async () => ['recovered'], true);
  assert.deepEqual(resource.getSnapshot().data, ['recovered']);
  assert.equal(resource.getSnapshot().error, null);
});

test('timed out refresh preserves cache; late response cannot overwrite recovery', async () => {
  const resource = createOverviewResource(10);
  await resource.load(async () => ['old'], true);
  const updatedAt = resource.getSnapshot().updatedAt;
  const late = deferred();
  await resource.load(() => late.promise, true);
  assert.deepEqual(resource.getSnapshot().data, ['old']);
  assert.equal(resource.getSnapshot().updatedAt, updatedAt);
  await resource.load(async () => ['new'], true);
  late.resolve(['stale']);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(resource.getSnapshot().data, ['new']);
  assert.equal(resource.getSnapshot().error, null);
});

test('timeout error is retained when abort rejects the underlying fetch', async () => {
  const resource = createOverviewResource(10);
  await resource.load(signal => new Promise((_, reject) => {
    signal.addEventListener('abort', () => reject(new Error('AbortError')));
  }), true);
  assert.match(resource.getSnapshot().error, /超时/);
  assert.equal(resource.getSnapshot().loading, false);
});
