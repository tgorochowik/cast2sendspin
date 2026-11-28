import { Player, Constants } from 'yt-cast-receiver';

export class BridgePlayer extends Player {
  constructor(worker, config = {}) {
    super();
    this.worker = worker;
    this.replacing = 0;
    this.yielding = false;
    this.loadedSelection = null;
    this.gapless = config.gapless_next_track === true;
    this.automaticSelection = null;
    this.lookaheadKey = null;
    this.lookaheadSentAt = 0;
    this.on('state', () => this.observeNext());
    for (const event of ['playlistSet', 'playlistUpdated', 'playlistCleared', 'playlistAdded',
      'videoAdded', 'videoRemoved', 'videoSelected', 'autoplayModeChange']) {
      this.queue.on(event, () => this.observeNext());
    }
  }
  configurePlayback(settings) {
    if (settings.gapless_next_track === undefined) return;
    this.gapless = settings.gapless_next_track;
    this.lookaheadKey = null;
    if (this.loadedSelection) this.loadedSelection.playback_id = this.worker.state.playback_id;
    this.observeNext();
  }
  selection(video) {
    return video ? {
      video_id: video.id,
      occurrence: { playlist: video.context?.playlistId ?? null, index: video.context?.index ?? null },
      context: { ctt: video.context?.ctt, params: video.context?.params }
    } : null;
  }
  observeNext() {
    if (!this.gapless || this.replacing || this.automaticSelection || this.yielding) return;
    const state = this.queue.getState();
    // A queue edit may select the next item before doPlay has promoted it.
    if (state.current && (state.current.id !== this.loadedSelection?.id
        || state.current.context?.index !== this.loadedSelection?.index)) return;
    const remaining = this.worker.state.duration - this.worker.state.position;
    const candidate = state.next || (this.autoplayMode === Constants.AUTOPLAY_MODES.ENABLED
      ? state.autoplay : null);
    const selection = this.loadedSelection && remaining > 0 && remaining <= 90
      ? this.selection(candidate) : null;
    // Keep this private; it contains sender credentials.
    const key = JSON.stringify(selection);
    if (key === this.lookaheadKey && performance.now() - this.lookaheadSentAt < 30000) return;
    this.lookaheadKey = key;
    this.lookaheadSentAt = performance.now();
    void this.request('lookahead', { selection });
  }
  async advanceAutomatically(message) {
    if (this.gapless && message.playback_id !== undefined
        && message.playback_id !== this.loadedSelection?.playback_id) return false;
    if (!this.gapless || !message.handoff_id) return this.next();
    if (this.automaticSelection || this.queue.isUpdating
        || this.loadedSelection?.id !== message.video_id) return false;
    let video;
    if (this.queue.hasNext) {
      // Playlist.next commits its selection synchronously, then awaits a network
      // refresh of subsequent items. Do NOT put that refresh on the audio path.
      const refresh = this.queue.next();
      video = this.queue.current;
      void refresh.then(() => this.notifyExternalStateChange()).catch(() => {});
    } else if (this.autoplayMode === Constants.AUTOPLAY_MODES.ENABLED) {
      video = this.queue.autoplay;
    }
    if (!video) return this.stop();
    this.automaticSelection = { video, handoff: message.handoff_id };
    try { return await this.play(video, 0); }
    finally { this.automaticSelection = null; this.observeNext(); }
  }
  async play(video, position, AID) {
    this.replacing++;
    try { return await super.play(video, position, AID); }
    finally { this.replacing--; this.observeNext(); }
  }
  async request(method, args) {
    try {
      await this.worker.call(method, args);
      return true;
    } catch {
      return false;
    }
  }
  async doPlay(video, position) {
    // Only transfer fields needed for sender-authorized media resolution.
    // Never persist this context or include it in diagnostics.
    const result = await this.request('play', {
      video_id: video.id, position,
      context: { ctt: video.context?.ctt, params: video.context?.params },
      ...(this.gapless ? {
        occurrence: this.selection(video).occurrence,
        handoff_id: this.automaticSelection?.video === video
          ? this.automaticSelection.handoff : undefined
      } : {})
    });
    if (result) this.loadedSelection = {
      id: video.id, index: video.context?.index,
      ...(this.gapless ? { playback_id: this.worker.state.playback_id } : {})
    };
    return result;
  }
  async doPause() {
    this.lookaheadKey = null;
    return this.request('pause');
  }
  async doResume() { return this.request('resume'); }
  async doStop() {
    if (this.yielding) return true;
    const selected = this.queue.current;
    // setPlaylist changes selection and explicitly stops before calling play(),
    // outside our play() wrapper. Keep the MA input selected during replacement.
    const queueReplacement = selected && this.loadedSelection && (
      selected.id !== this.loadedSelection.id
      || selected.context?.index !== this.loadedSelection.index
    );
    const replacing = this.replacing || queueReplacement;
    if (!replacing) {
      this.loadedSelection = null;
      this.lookaheadKey = null;
    }
    return this.request(replacing ? 'track_stop' : 'finish',
      replacing && this.automaticSelection
        ? { handoff_id: this.automaticSelection.handoff } : undefined);
  }
  async doSeek(position) {
    this.lookaheadKey = null;
    return this.request('seek', { position });
  }
  async doSetVolume(volume) { return this.request('volume', volume); }
  async doGetVolume() { return this.worker.state.volume; }
  async doGetPosition() { return this.worker.state.position; }
  async doGetDuration() { return this.worker.state.duration; }
  async reset(AID) {
    this.loadedSelection = null;
    this.lookaheadKey = null;
    // Even if Player is already idle (e.g. Stop Casting during extraction),
    // invalidate the pending load and relinquish its MA destination.
    if (!this.yielding) await this.request('finish');
    return super.reset(AID);
  }
  async yieldToMA() {
    this.yielding = true;
    try { await super.reset(); }
    finally { this.yielding = false; }
  }
}
