import test from 'node:test';
import assert from 'node:assert/strict';
import { BridgePlayer } from '../src/bridge-player.mjs';

function fixture() {
  const calls = [];
  const worker = {
    state: { position: 10, duration: 200, volume: { level: 24, muted: false } },
    async call(method) { calls.push(method); return this.state; }
  };
  const player = new BridgePlayer(worker);
  player.setLogger({ info() {}, debug() {}, warn() {}, error() {} });
  player.queue.setRequestHandler({ reset() {} });
  return { player, calls };
}

test('changing track does not release the MA input or cycle power', async () => {
  const { player, calls } = fixture();
  await player.play({ id: 'Kf5pXDhx5Vc' }, 0);
  calls.length = 0;
  await player.play({ id: 'enPg09IpUjU' }, 0);
  assert.deepEqual(calls, ['track_stop', 'play']);
});

test('explicit stop releases the casting session', async () => {
  const { player, calls } = fixture();
  await player.play({ id: 'Kf5pXDhx5Vc' }, 0);
  calls.length = 0;
  await player.stop();
  assert.deepEqual(calls, ['finish']);
});

test('setPlaylist stop before play keeps the MA input selected', async () => {
  const { player, calls } = fixture();
  await player.play({ id: 'Kf5pXDhx5Vc' }, 0);
  calls.length = 0;
  player.queue.setAsCurrent({ id: 'enPg09IpUjU' });
  await player.stop();
  assert.deepEqual(calls, ['track_stop']);
  await player.play({ id: 'enPg09IpUjU' }, 0);
  calls.length = 0;
  await player.stop();
  assert.deepEqual(calls, ['finish']);
});

test('a repeated video at a new queue index is still a track replacement', async () => {
  const { player, calls } = fixture();
  await player.play({ id: 'Kf5pXDhx5Vc', context: { index: 0 } }, 0);
  calls.length = 0;
  player.queue.setAsCurrent({ id: 'Kf5pXDhx5Vc', context: { index: 1 } });
  // Playlist.setAsCurrent deliberately ignores identical IDs; use its public
  // snapshot only in a stub here to exercise repeated-video queue selections.
  Object.defineProperty(player.queue, 'current', {
    get: () => ({ id: 'Kf5pXDhx5Vc', context: { index: 1 } })
  });
  await player.stop();
  assert.deepEqual(calls, ['track_stop']);
});

test('reset while idle still cancels pending worker loads', async () => {
  const { player, calls } = fixture();
  await player.reset();
  assert.deepEqual(calls, ['finish']);
});

test('yielding to MA does not stop the new owner', async () => {
  const { player, calls } = fixture();
  await player.play({ id: 'Kf5pXDhx5Vc' }, 0);
  calls.length = 0;
  await player.yieldToMA();
  assert.deepEqual(calls, []);
});

test('sender credentials and params reach the worker, without unrelated session fields', async () => {
  let request;
  const player = new BridgePlayer({
    async call(method, args) { request = { method, args }; }
  });
  assert.equal(await player.doPlay({
    id: 'ZFZM6jDTWd4', context: { ctt: 'synthetic-token', params: 'params', unrelated: 'omit' }
  }, 12), true);
  assert.deepEqual(request, {
    method: 'play', args: {
      video_id: 'ZFZM6jDTWd4', position: 12,
      context: { ctt: 'synthetic-token', params: 'params' }
    }
  });
});

function gaplessFixture() {
  const calls = [];
  const worker = {
    state: { position: 130, duration: 200, volume: { level: 24, muted: false } },
    async call(method, args) { calls.push({ method, args }); return this.state; }
  };
  const player = new BridgePlayer(worker, { gapless_next_track: true });
  player.setLogger({ info() {}, debug() {}, warn() {}, error() {} });
  player.queue.setRequestHandler({ reset() {} });
  return { player, worker, calls };
}

const currentVideo = { id: 'enPg09IpUjU', context: { index: 0, playlistId: 'list', ctt: 'current' } };
const nextVideo = { id: 'Kf5pXDhx5Vc', context: {
  index: 1, playlistId: 'list', ctt: 'next-private-token', params: 'next-params', unrelated: 'omit'
} };

test('lookahead observes only next item authorization and never navigates to inspect it', async () => {
  const { player, calls } = gaplessFixture();
  player.loadedSelection = { id: currentVideo.id, index: 0 };
  player.queue.getState = () => ({ current: currentVideo, next: nextVideo });
  player.next = () => { throw new Error('Observation must not advance'); };
  player.observeNext();
  await Promise.resolve();
  assert.deepEqual(calls, [{
    method: 'lookahead', args: { selection: {
      video_id: nextVideo.id, occurrence: { playlist: 'list', index: 1 },
      context: { ctt: 'next-private-token', params: 'next-params' }
    } }
  }]);
  player.observeNext();
  assert.equal(calls.length, 1);
});

test('queue edits invalidate preparation but selection/promotion interval cannot evict it', async () => {
  const { player, calls } = gaplessFixture();
  player.loadedSelection = { id: currentVideo.id, index: 0 };
  let state = { current: currentVideo, next: nextVideo };
  player.queue.getState = () => state;
  player.observeNext();
  state = { current: nextVideo, next: null };
  player.observeNext();
  assert.equal(calls.length, 1);
  state = { current: currentVideo, next: null };
  player.observeNext();
  assert.deepEqual(calls[1], { method: 'lookahead', args: { selection: null } });
});

test('lookahead waits until final 90 seconds and honors disabled autoplay', () => {
  const { player, worker, calls } = gaplessFixture();
  player.loadedSelection = { id: currentVideo.id, index: 0 };
  player.queue.getState = () => ({ current: currentVideo, next: nextVideo });
  worker.state.position = 10;
  player.observeNext();
  assert.equal(calls[0].args.selection, null);
  worker.state.position = 130;
  player.queue.getState = () => ({ current: currentVideo, autoplay: nextVideo });
  player.observeNext();
  assert.equal(calls.length, 1);
});

test('automatic transition does not await queue refresh and carries explicit handoff', async () => {
  const { player, calls } = gaplessFixture();
  await player.play(currentVideo, 0);
  calls.length = 0;
  let selected = currentVideo;
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  Object.defineProperties(player.queue, {
    current: { get: () => selected },
    hasNext: { get: () => true }
  });
  player.queue.next = async () => { selected = nextVideo; await gate; return selected; };
  player.queue.getState = () => ({ current: selected, next: null });
  try {
    const result = await Promise.race([
      player.advanceAutomatically({ video_id: currentVideo.id, handoff_id: 7 }),
      new Promise((_, reject) => setTimeout(() => reject(new Error('Waited for refresh')), 200))
    ]);
    assert.equal(result, true);
    const stop = calls.find(call => call.method === 'track_stop');
    assert.deepEqual(stop.args, { handoff_id: 7 });
    const play = calls.find(call => call.method === 'play');
    assert.equal(play.args.handoff_id, 7);
    assert.deepEqual(play.args.occurrence, { playlist: 'list', index: 1 });
    assert.equal(play.args.context.ctt, 'next-private-token');
  } finally { release(); }
});

test('stale automatic EOF cannot advance a different selection', async () => {
  const { player, calls } = gaplessFixture();
  player.loadedSelection = { id: nextVideo.id, index: 1 };
  player.queue.next = () => { throw new Error('Must not navigate'); };
  assert.equal(await player.advanceAutomatically({ video_id: currentVideo.id, handoff_id: 7 }), false);
  assert.deepEqual(calls, []);
});

test('stale EOF cannot advance a later occurrence of the same video', async () => {
  const { player, calls } = gaplessFixture();
  player.loadedSelection = { id: currentVideo.id, index: 1, playback_id: 5 };
  player.queue.next = () => { throw new Error('Must not navigate'); };
  assert.equal(await player.advanceAutomatically({
    video_id: currentVideo.id, playback_id: 3, handoff_id: 7
  }), false);
  assert.deepEqual(calls, []);
});

test('manual skips do not acquire automatic handoff privileges', async () => {
  const { player, calls } = gaplessFixture();
  await player.play(currentVideo, 0);
  await player.play(nextVideo, 0);
  const play = calls.filter(call => call.method === 'play').at(-1);
  assert.equal(play.args.handoff_id, undefined);
});

test('installed Playlist commits repeated-video occurrence before its async refresh', async () => {
  const { player, calls } = gaplessFixture();
  const repeated = { ...nextVideo, id: currentVideo.id };
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  let requests = 0;
  player.queue.setLogger({ info() {}, debug() {}, warn() {}, error() {} });
  player.queue.setRequestHandler({
    reset() {},
    async getPreviousNextVideosAbortable() {
      requests++;
      if (requests > 1) await gate;
      return { next: repeated };
    }
  });
  await player.queue.updateByMessage({
    name: 'setPlaylist',
    payload: { listId: 'list', videoIds: `${currentVideo.id},${currentVideo.id}`,
      currentIndex: '0', videoId: currentVideo.id, ctt: 'current' }
  }, {});
  await player.play(player.queue.current, 0);
  calls.length = 0;
  try {
    assert.equal(await player.advanceAutomatically({ video_id: currentVideo.id, handoff_id: 8 }), true);
    assert.equal(player.queue.current.context.index, 1);
    assert.equal(player.loadedSelection.index, 1);
    assert.equal(calls.find(call => call.method === 'play').args.occurrence.index, 1);
    assert.equal(requests, 2);
  } finally { release(); }
});

test('live enabling prepares the next item and adopts current playback identity without replay', async () => {
  const { player, worker, calls } = gaplessFixture();
  player.gapless = false;
  player.loadedSelection = { id: currentVideo.id, index: 0 };
  worker.state.playback_id = 12;
  player.queue.getState = () => ({ current: currentVideo, next: nextVideo });
  player.configurePlayback({ gapless_next_track: true, gapless_buffer_seconds: 30 });
  assert.equal(player.loadedSelection.playback_id, 12);
  assert.equal(player.gapless, true);
  assert.deepEqual(calls.map(call => call.method), ['lookahead']);
  player.configurePlayback({ gapless_next_track: false, gapless_buffer_seconds: 30 });
  player.observeNext();
  assert.equal(player.gapless, false);
  assert.equal(calls.length, 1);
});
