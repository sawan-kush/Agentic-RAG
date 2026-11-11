// "Listen" button support: asks the backend to read an answer aloud and plays it. Only one answer plays at a time.
import { api, errorText } from "./api";

export type SpeechState = "idle" | "loading" | "playing";

let currentId: string | null = null;
let state: SpeechState = "idle";
let audio: HTMLAudioElement | null = null;
let token = 0;  // bumped on every start/stop, so a slow response from an earlier click can't start playing later
const listeners = new Set<() => void>();
const recent = new Map<string, string>();  // answer text -> audio blob URL (kept for a few answers so replaying is instant)
const KEEP = 6;

const emit = () => listeners.forEach((l) => l());
export const subscribe = (l: () => void) => { listeners.add(l); return () => { listeners.delete(l); }; };
export const speechState = (id: string): SpeechState => (currentId === id ? state : "idle");

function set(id: string | null, s: SpeechState) { currentId = id; state = s; emit(); }

export function stopSpeaking() {
  token++;
  if (audio) { audio.onended = audio.onerror = null; audio.pause(); audio = null; }
  set(null, "idle");
}

/** Reads `text` aloud. Resolves to an error message, or null if it played (or was stopped) normally. */
export async function speak(id: string, text: string): Promise<string | null> {
  stopSpeaking();
  const mine = token;
  set(id, "loading");
  try {
    let url = recent.get(text);
    if (!url) {
      const res = await api("/tts", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }) });
      if (!res.ok) { if (mine === token) set(null, "idle"); return await errorText(res); }
      url = URL.createObjectURL(await res.blob());
      recent.set(text, url);
      if (recent.size > KEEP) { const [oldest] = recent.keys(); URL.revokeObjectURL(recent.get(oldest)!); recent.delete(oldest); }
    }
    if (mine !== token) return null;  // you pressed stop (or another Listen) while this was loading
    const a = new Audio(url);
    audio = a;
    a.onended = () => { if (mine === token) set(null, "idle"); };
    a.onerror = () => { if (mine === token) set(null, "idle"); };
    await a.play();
    if (mine === token) set(id, "playing");
    return null;
  } catch {
    if (mine === token) set(null, "idle");
    return "Couldn't play the audio. Is the backend running?";
  }
}