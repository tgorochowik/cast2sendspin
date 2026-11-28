import { randomUUID } from 'node:crypto';

export function playbackSettings(registry, config = {}) {
  const value = registry.playback?.stop_receiver_on_seek
    ?? config.stop_receiver_on_seek
    ?? (config.seek_without_output_stop === true ? false : true);
  if (typeof value !== 'boolean') throw new Error('Seek stop setting must be boolean');
  const gapless = registry.playback?.gapless_next_track ?? config.gapless_next_track ?? false;
  const seconds = registry.playback?.gapless_buffer_seconds ?? config.gapless_buffer_seconds ?? 60;
  validateGapless(gapless, seconds);
  return { stop_receiver_on_seek: value, gapless_next_track: gapless, gapless_buffer_seconds: seconds };
}

function validateGapless(enabled, seconds) {
  if (typeof enabled !== 'boolean') throw new Error('Gapless setting must be boolean');
  if (!Number.isInteger(seconds) || seconds < 1 || seconds > 60) {
    throw new Error('Gapless buffer must be an integer from 1 to 60 seconds');
  }
}

export function setPlaybackSettings(registry, input) {
  if (typeof input?.stop_receiver_on_seek !== 'boolean') {
    throw new Error('Seek stop setting must be boolean');
  }
  const next = { ...registry.playback, ...input };
  validateGapless(next.gapless_next_track === undefined ? false : next.gapless_next_track,
    next.gapless_buffer_seconds === undefined ? 60 : next.gapless_buffer_seconds);
  registry.playback = playbackSettings({ playback: next });
}

// Playback preferences are delivered live; unrelated changes still restart.
export function configFingerprint(config) {
  const { stop_receiver_on_seek, seek_without_output_stop,
    gapless_next_track, gapless_buffer_seconds, ...rest } = config;
  return JSON.stringify(rest);
}

export function requestPlaybackSettings(child, settings, timeout = 5000) {
  return new Promise((resolve, reject) => {
    const id = randomUUID();
    let settled = false;
    const finish = error => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      child.off('message', message);
      child.off('exit', exited);
      if (error) reject(new Error('Receiver settings not acknowledged'));
      else resolve();
    };
    const message = data => {
      if (data?.type !== 'playback-settings-result' || data.request_id !== id) return;
      finish(data.ok !== true);
    };
    const exited = () => finish(true);
    const timer = setTimeout(() => finish(true), timeout);
    child.on('message', message);
    child.once('exit', exited);
    try {
      child.send({ type: 'playback-settings', request_id: id, ...settings },
        error => { if (error) finish(true); });
    } catch { finish(true); }
  });
}

export function bindPlaybackSettings(channel, worker, onApplied = () => {}) {
  const listener = async data => {
    if (data?.type !== 'playback-settings'
        || typeof data.request_id !== 'string' || data.request_id.length > 64
        || typeof data.stop_receiver_on_seek !== 'boolean') return;
    let ok = true;
    try {
      const settings = { stop_receiver_on_seek: data.stop_receiver_on_seek };
      if (data.gapless_next_track !== undefined || data.gapless_buffer_seconds !== undefined) {
        validateGapless(data.gapless_next_track, data.gapless_buffer_seconds);
        Object.assign(settings, {
          gapless_next_track: data.gapless_next_track, gapless_buffer_seconds: data.gapless_buffer_seconds
        });
      }
      await worker.call('gapless_next_track' in settings ? 'configure_playback' : 'configure_seek', settings);
      await onApplied(settings);
    } catch { ok = false; }
    try {
      channel.send({
        type: 'playback-settings-result', request_id: data.request_id, ok
      }, () => {});
    } catch { /* The manager may already have exited. */ }
  };
  channel.on('message', listener);
  return () => channel.off('message', listener);
}
