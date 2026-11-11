// Browser audio helpers shared by speech-to-text (record -> WAV file) and voice mode (stream the mic, play the replies).
// Gemini wants 16 kHz 16-bit mono PCM going in, and sends 24 kHz 16-bit mono PCM coming out.

export const MIC_RATE = 16000;
export const SPEAKER_RATE = 24000;

/** Can this browser record audio? (Needs getUserMedia and AudioWorklet, i.e. any current browser over https or localhost.) */
export function canRecord(): boolean {
  return typeof navigator !== "undefined" && !!navigator.mediaDevices?.getUserMedia && typeof AudioWorkletNode !== "undefined";
}

const toInt16 = (v: number) => Math.round(Math.max(-1, Math.min(1, v)) * 32767);

/** Converts microphone audio (floats at the device's sample rate, e.g. 48 kHz) to 16 kHz 16-bit PCM.
 *  Output sample k is the average of input samples floor(k*r) .. floor((k+1)*r) - 1, where r = fromRate / toRate.
 *  Every input sample is used exactly once, and because the positions are computed from whole numbers (no running
 *  fractions), feeding small pieces gives exactly the same result as feeding everything at once. */
export class Downsampler {
  private carry = new Float32Array(0);  // input not used yet
  private base = 0;                     // input index (counted from the very start) of carry[0]
  private made = 0;                     // output samples produced so far
  constructor(private fromRate: number, private toRate = MIC_RATE) {}

  private at(k: number) { return Math.floor((k * this.fromRate) / this.toRate); }

  push(chunk: Float32Array): Int16Array {
    const data = new Float32Array(this.carry.length + chunk.length);
    data.set(this.carry); data.set(chunk, this.carry.length);
    const out: number[] = [];
    for (;;) {
      const a = this.at(this.made) - this.base;
      const b = Math.max(a + 1, this.at(this.made + 1) - this.base);
      if (b > data.length) break;       // this output sample needs input that hasn't arrived yet
      let sum = 0;
      for (let i = a; i < b; i++) sum += data[i];
      out.push(toInt16(sum / (b - a)));
      this.made++;
    }
    const used = this.at(this.made) - this.base;
    this.carry = data.slice(used);
    this.base += used;
    return Int16Array.from(out);
  }
}

export function concatPcm(parts: Int16Array[]): Int16Array {
  const out = new Int16Array(parts.reduce((n, p) => n + p.length, 0));
  let at = 0;
  for (const p of parts) { out.set(p, at); at += p.length; }
  return out;
}

/** A standard mono 16-bit WAV file, which every speech model accepts, whatever browser recorded it. */
export function encodeWav(pcm: Int16Array, rate = MIC_RATE): Blob {
  const head = new DataView(new ArrayBuffer(44));
  const text = (at: number, s: string) => { for (let i = 0; i < s.length; i++) head.setUint8(at + i, s.charCodeAt(i)); };
  text(0, "RIFF"); head.setUint32(4, 36 + pcm.byteLength, true); text(8, "WAVE");
  text(12, "fmt "); head.setUint32(16, 16, true); head.setUint16(20, 1, true); head.setUint16(22, 1, true);
  head.setUint32(24, rate, true); head.setUint32(28, rate * 2, true); head.setUint16(32, 2, true); head.setUint16(34, 16, true);
  text(36, "data"); head.setUint32(40, pcm.byteLength, true);
  return new Blob([head.buffer, pcm.buffer.slice(pcm.byteOffset, pcm.byteOffset + pcm.byteLength) as ArrayBuffer], { type: "audio/wav" });
}

const rms = (a: Float32Array) => { let s = 0; for (let i = 0; i < a.length; i++) s += a[i] * a[i]; return Math.sqrt(s / (a.length || 1)); };

// Runs on the audio thread and hands every 128-sample block of microphone audio to the page.
const WORKLET = `class MicCapture extends AudioWorkletProcessor {
  process(inputs) { const ch = inputs[0] && inputs[0][0]; if (ch) this.port.postMessage(ch.slice(0)); return true; }
}
registerProcessor("mic-capture", MicCapture);`;

export type Mic = { stop: () => void; setMuted: (muted: boolean) => void };

/** Opens the microphone and calls onPcm with ~100 ms chunks of 16 kHz PCM. Throws if access is refused. */
export async function startMic(onPcm: (pcm: Int16Array) => void, onLevel?: (level: number) => void): Promise<Mic> {
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },  // echo cancelling keeps the assistant from hearing itself
  });
  const ctx = new AudioContext();
  try {
    await ctx.resume();
    const url = URL.createObjectURL(new Blob([WORKLET], { type: "text/javascript" }));
    try { await ctx.audioWorklet.addModule(url); } finally { URL.revokeObjectURL(url); }
  } catch (e) {
    stream.getTracks().forEach((t) => t.stop()); void ctx.close();
    throw e;
  }
  const source = ctx.createMediaStreamSource(stream);
  const node = new AudioWorkletNode(ctx, "mic-capture");
  const silent = ctx.createGain(); silent.gain.value = 0;     // the worklet must be wired to the output for the browser to run it
  const down = new Downsampler(ctx.sampleRate);
  let muted = false, pending: Int16Array[] = [], pendingLen = 0;

  const flush = () => { if (pendingLen) { onPcm(concatPcm(pending)); pending = []; pendingLen = 0; } };
  node.port.onmessage = (e: MessageEvent<Float32Array>) => {
    onLevel?.(muted ? 0 : rms(e.data));
    if (muted) return;
    const pcm = down.push(e.data);
    pending.push(pcm); pendingLen += pcm.length;
    if (pendingLen >= MIC_RATE / 10) flush();
  };
  source.connect(node); node.connect(silent); silent.connect(ctx.destination);

  return {
    setMuted(m) { muted = m; if (m) flush(); },
    stop() {
      flush();
      node.port.onmessage = null;
      source.disconnect(); node.disconnect(); silent.disconnect();
      stream.getTracks().forEach((t) => t.stop());
      void ctx.close();
    },
  };
}

/** Plays the 24 kHz PCM that arrives from Gemini in small pieces, back to back, and can cut it off instantly
 *  (when you interrupt the assistant). */
export class PcmPlayer {
  private ctx = new AudioContext();
  private analyser = this.ctx.createAnalyser();
  private sources = new Set<AudioBufferSourceNode>();
  private next = 0;  // when the next piece should start

  constructor() { this.analyser.fftSize = 256; this.analyser.connect(this.ctx.destination); }

  resume() { return this.ctx.resume(); }

  enqueue(bytes: ArrayBuffer) {
    const pcm = new Int16Array(bytes.slice(0, bytes.byteLength - (bytes.byteLength % 2)));
    if (!pcm.length) return;
    const buffer = this.ctx.createBuffer(1, pcm.length, SPEAKER_RATE);
    const ch = buffer.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 32768;
    const src = this.ctx.createBufferSource();
    src.buffer = buffer; src.connect(this.analyser);
    const at = Math.max(this.next, this.ctx.currentTime + 0.03);  // a small lead avoids gaps between pieces
    src.start(at); this.next = at + buffer.duration;
    this.sources.add(src);
    src.onended = () => this.sources.delete(src);
  }

  /** Stops everything that is queued or playing. */
  flush() {
    for (const s of this.sources) { try { s.stop(); } catch { /* already finished */ } }
    this.sources.clear(); this.next = 0;
  }

  get playing() { return this.sources.size > 0 && this.next > this.ctx.currentTime; }

  level() {
    const data = new Float32Array(this.analyser.fftSize);
    this.analyser.getFloatTimeDomainData(data);
    return rms(data);
  }

  close() { this.flush(); void this.ctx.close(); }
}