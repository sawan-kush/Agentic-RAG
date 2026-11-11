// Voice mode client: talks to the backend's /voice WebSocket (which talks to the Gemini Live API).
// Microphone audio goes up as binary frames, spoken replies come back as binary frames, and small JSON messages
// carry captions and status. All the protocol details are documented in backend/app/voice.py.
import { supabase } from "./supabase/client";
import { PcmPlayer, startMic, type Mic } from "./audio";

export type VoiceState = "connecting" | "listening" | "searching" | "speaking" | "error" | "ended";
export type Role = "user" | "ai";

export type VoiceHandlers = {
  onState: (s: VoiceState) => void;
  onCaption: (role: Role, text: string, startsNewLine: boolean) => void;
  onSaved: (conversationId: string) => void;
  onError: (message: string) => void;
  onLevel?: (level: number) => void;  // 0..1 loudness of whoever is talking, to animate the orb
};

/** http://host:8000 -> ws://host:8000/voice (https -> wss) */
export const voiceUrl = () => `${(process.env.NEXT_PUBLIC_API_URL ?? "").replace(/^http/, "ws")}/voice`;

export class VoiceSession {
  private ws: WebSocket | null = null;
  private mic: Mic | null = null;
  private player: PcmPlayer | null = null;
  private state: VoiceState = "connecting";
  private ended = false;
  private muted = false;
  private turnDone = false;               // Gemini finished its turn; we only go back to "listening" once the speaker has caught up
  private lineOpen = { user: false, ai: false };
  private micLevel = 0;
  private poll: ReturnType<typeof setInterval> | null = null;

  constructor(private h: VoiceHandlers, private conversationId: string | null) {}

  private set(s: VoiceState) { if (this.state !== s && !this.ended) { this.state = s; this.h.onState(s); } }

  private fail(message: string) {
    if (this.ended) return;
    this.set("error"); this.h.onError(message);
    this.teardown();
  }

  async start() {
    try {
      this.player = new PcmPlayer();
      await this.player.resume();
      const { data: { session } } = await supabase.auth.getSession();
      const ws = new WebSocket(voiceUrl());
      ws.binaryType = "arraybuffer";
      this.ws = ws;
      ws.onopen = () => ws.send(JSON.stringify({ type: "start", token: session?.access_token, conversation_id: this.conversationId }));
      ws.onmessage = (e) => this.onMessage(e);
      ws.onerror = () => this.fail("Couldn't reach the voice service. Is the backend running?");
      ws.onclose = () => this.fail("The voice connection closed. Please start again.");
      this.poll = setInterval(() => this.tick(), 80);
    } catch {
      this.fail("Couldn't start voice mode in this browser.");
    }
  }

  private tick() {
    const speaking = !!this.player?.playing;
    this.h.onLevel?.(speaking ? Math.min(1, this.player!.level() * 4) : Math.min(1, this.micLevel * 6));
    if (this.state === "speaking" && this.turnDone && !speaking) this.set("listening");
  }

  private async onMessage(e: MessageEvent) {
    if (typeof e.data !== "string") {              // speech from the assistant
      this.turnDone = false;
      this.player?.enqueue(e.data as ArrayBuffer);
      this.set("speaking");
      return;
    }
    let m: { type: string; [k: string]: unknown };
    try { m = JSON.parse(e.data); } catch { return; }
    switch (m.type) {
      case "ready": return this.openMic();
      case "transcript": {
        const role = m.role as Role;
        this.h.onCaption(role, String(m.text ?? ""), !this.lineOpen[role]);
        this.lineOpen[role] = true;
        if (role === "user" && this.state === "speaking") this.set("listening");
        return;
      }
      case "status": return this.set(m.state === "searching" ? "searching" : "speaking");
      case "interrupted": this.player?.flush(); this.turnDone = true; return this.set("listening");
      case "turn_complete": this.turnDone = true; this.lineOpen = { user: false, ai: false }; return;
      case "saved": return this.h.onSaved(String(m.conversation_id));
      case "error": return this.fail(String(m.message ?? "Voice mode stopped."));
    }
  }

  private async openMic() {
    try {
      this.mic = await startMic(
        (pcm) => { if (this.ws?.readyState === WebSocket.OPEN && !this.muted) this.ws.send(pcm); },
        (level) => { this.micLevel = level; });
      this.set("listening");
    } catch {
      this.fail("Microphone access was blocked. Allow it in your browser's address bar, then try again.");
    }
  }

  setMuted(muted: boolean) {
    this.muted = muted;
    this.mic?.setMuted(muted);
    if (muted && this.ws?.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify({ type: "pause" }));  // tells Gemini the stream paused
  }

  private teardown() {
    if (this.poll) clearInterval(this.poll);
    this.poll = null;
    this.mic?.stop(); this.mic = null;
    this.player?.close(); this.player = null;
    if (this.ws) { this.ws.onopen = this.ws.onmessage = this.ws.onerror = this.ws.onclose = null; try { this.ws.close(); } catch { /* already closed */ } }
    this.ws = null;
  }

  /** Ends the conversation: closes the microphone, the speaker and the connection. */
  stop() {
    if (this.ended) return;
    if (this.ws?.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify({ type: "stop" }));
    this.teardown();
    this.ended = true;
  }
}