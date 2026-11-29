(function () {
  const MESSAGES = {
    unsupported: 'Voice input is not supported in this browser. Please use Google Chrome or Microsoft Edge.',
    insecure: 'Voice input needs a secure connection. Open this site with https:// (or localhost) and try again.',
    blocked: 'Microphone is blocked. Allow microphone access in the browser address bar and reload.',
    nomic: 'No microphone found or it is turned off.',
    nospeech: 'No speech detected. Speak clearly and try again.',
    network: 'Speech recognition needs internet access and Chrome speech service. Check your network or type your message.',
    busy: 'Microphone is busy or not readable. Close other apps using it and try again.'
  };
  const state = { rec: null, listening: false, starting: false, suppressed: false, ctx: null };
  const toast = (msg) => { if (typeof window.showToast === 'function') window.showToast(msg, 'warning'); };
  const emitInput = (el) => {
    if (!el || typeof el.dispatchEvent !== 'function') return;
    const ev = typeof Event === 'function' ? new Event('input', { bubbles: true }) : { type: 'input', bubbles: true };
    el.dispatchEvent(ev);
  };
  function status(msg, tone) {
    const n = state.ctx && state.ctx.statusEl;
    if (!n) return;
    n.textContent = msg || '';
    n.classList.toggle('hidden', !msg);
    n.classList.toggle('text-[var(--status-danger)]', tone !== 'info' && tone !== 'success');
    n.classList.toggle('text-[var(--accent-primary)]', tone === 'info');
    n.classList.toggle('text-[var(--status-success)]', tone === 'success');
  }
  function warn(msg) { status(msg, 'danger'); toast(msg); }
  function setUi(active) {
    state.listening = Boolean(active);
    const c = state.ctx; if (!c) return;
    if (c.micBtn) { c.micBtn.setAttribute('aria-pressed', active ? 'true' : 'false'); c.micBtn.classList.toggle('ep-mic-listening', Boolean(active)); }
    if (c.input) c.input.placeholder = active ? 'Listening... speak now' : c.getPlaceholder();
  }
  function stop() {
    state.suppressed = true;
    const rec = state.rec;
    state.rec = null;
    if (rec && state.listening) { try { rec.stop(); } catch (e) {} }
    setUi(false);
  }
  function errorMessage(code) {
    if (code === 'not-allowed' || code === 'service-not-allowed') return MESSAGES.blocked;
    if (code === 'audio-capture') return MESSAGES.nomic;
    if (code === 'no-speech') return MESSAGES.nospeech;
    if (code === 'network') return MESSAGES.network;
    if (code === 'aborted') return '';
    return 'Voice input failed (error: ' + (code || 'unknown') + '). Please try again.';
  }
  function mediaErrorMessage(err) {
    const name = err && err.name;
    if (name === 'NotAllowedError' || name === 'SecurityError' || name === 'PermissionDeniedError') return MESSAGES.blocked;
    if (name === 'NotFoundError' || name === 'DevicesNotFoundError' || name === 'OverconstrainedError') return MESSAGES.nomic;
    if (name === 'NotReadableError' || name === 'AbortError') return MESSAGES.busy;
    return 'Could not access the microphone (' + (name || 'unknown error') + ').';
  }
  function startRecognition(Rec) {
    let finalText = '', lastInterim = '', failed = false;
    state.suppressed = false;
    try {
      const rec = new Rec();
      state.rec = rec; rec.interimResults = true; rec.continuous = false; rec.lang = 'en-US';
      rec.onstart = () => { if (state.rec !== rec) return; status('Listening... speak now', 'info'); setUi(true); };
      rec.onresult = (ev) => {
        if (state.rec !== rec) return;
        let interim = '';
        for (let i = ev.resultIndex || 0; i < ev.results.length; i += 1) {
          const t = ev.results[i][0] ? String(ev.results[i][0].transcript || '') : '';
          if (ev.results[i].isFinal) finalText += t + ' '; else interim += t;
        }
        lastInterim = interim;
        if (state.ctx && state.ctx.input) {
          state.ctx.input.value = (finalText + interim).trim();
          emitInput(state.ctx.input);
        }
      };
      rec.onerror = (ev) => {
        if (state.rec !== rec) return;
        failed = true; setUi(false);
        const m = errorMessage(ev && ev.error);
        if (m) warn(m);
      };
      rec.onend = () => {
        const wasListening = state.listening;
        const suppressed = state.suppressed || state.rec !== rec;
        if (state.rec === rec) state.rec = null;
        setUi(false);
        if (suppressed) return;
        const captured = (finalText.trim() || lastInterim.trim());
        if (!failed && captured) {
          if (state.ctx && state.ctx.input) {
            state.ctx.input.value = captured;
            emitInput(state.ctx.input);
          }
          if (state.ctx && typeof state.ctx.onSpeechComplete === 'function') {
            status('', 'info');
            state.ctx.onSpeechComplete(captured);
          } else {
            status('Captured! Click Send or edit.', 'success');
            if (state.ctx && state.ctx.input && typeof state.ctx.input.focus === 'function') state.ctx.input.focus();
          }
          return;
        }
        if (!failed && wasListening && !captured) warn(MESSAGES.nospeech);
        if (state.ctx && state.ctx.input && typeof state.ctx.input.focus === 'function') state.ctx.input.focus();
      };
      rec.start();
    } catch (err) { setUi(false); warn('Could not start voice input (' + ((err && err.name) || 'error') + '). Please try again.'); }
  }
  function checkPermissionAndAudio() {
    const md = navigator.mediaDevices;
    const permCheck = (navigator.permissions && typeof navigator.permissions.query === 'function')
      ? navigator.permissions.query({ name: 'microphone' }).then((res) => { if (res && res.state === 'denied') throw { name: 'NotAllowedError' }; }).catch((e) => { if (e && e.name === 'NotAllowedError') throw e; })
      : Promise.resolve();
    return permCheck.then(() => {
      if (!md || typeof md.getUserMedia !== 'function') return Promise.resolve();
      return md.getUserMedia({ audio: true }).then((stream) => { stream.getTracks().forEach((t) => t.stop()); });
    });
  }
  function onClick() {
    if (state.starting) return;
    if (state.listening) { stop(); status(''); return; }
    const Rec = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Rec) { warn(MESSAGES.unsupported); return; }
    const secure = window.isSecureContext === true || /^(localhost|127\.0\.0\.1|\[::1\])$/.test((window.location && window.location.hostname) || '');
    if (!secure) { warn(MESSAGES.insecure); return; }
    state.starting = true; status('Requesting microphone...', 'info');
    checkPermissionAndAudio().then(() => { state.starting = false; startRecognition(Rec); }).catch((err) => { state.starting = false; setUi(false); warn(mediaErrorMessage(err)); });
  }
  function bind(ctx) {
    if (!ctx || !ctx.micBtn) return;
    state.ctx = ctx;
    if (ctx.micBtn.dataset.micBound === '1') return;
    ctx.micBtn.dataset.micBound = '1';
    ctx.micBtn.addEventListener('click', () => { state.ctx = ctx; onClick(); });
  }
  window.EpDockVoice = { bind, stop, clearStatus: () => status('') };
})();
