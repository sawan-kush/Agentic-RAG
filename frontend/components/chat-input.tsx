"use client";
import { useEffect, useRef, useState } from "react";
import { ArrowUp, AudioLines, FileAudio, Loader2, Mic, Plus, Search, Square } from "lucide-react";
import { motion } from "framer-motion";
import { api, errorText } from "@/lib/api";
import { canRecord, concatPcm, encodeWav, MIC_RATE, startMic, type Mic as MicHandle } from "@/lib/audio";

const MAX = 2000;                 // same limit the input always had
const MAX_RECORD_SECONDS = 120;   // a recording this long is ~4 MB as WAV, well under the backend's 10 MB limit
const MAX_AUDIO_MB = 10;          // mirrors backend/app/multimodal.py (the backend is the real check)
const AUDIO_ACCEPT = "audio/*,.wav,.mp3,.m4a,.aac,.ogg,.flac,.webm";

const clock = (s: number) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
const roundBtn = "focus-ring grid h-9 w-9 shrink-0 place-items-center rounded-full text-[var(--muted)] transition-colors hover:bg-[var(--hover-2)] hover:text-[var(--ink)] disabled:opacity-40";

// One unified pill: [search icon | input | mic / audio file / voice mode | "+" add files | round send button].
// The shared layoutId lets it glide from the centered empty state down to the sticky bottom bar.
export default function ChatInput({ value, onChange, onSubmit, busy, onUpload, onVoiceMode }: {
  value: string; onChange: (v: string) => void; onSubmit: (e: React.FormEvent) => void; busy: boolean;
  onUpload: () => void; onVoiceMode: () => void;
}) {
  const ref = useRef<HTMLInputElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const canSend = !busy && value.trim().length > 0;

  const [micOk, setMicOk] = useState(false);                        // decided after mount (it needs the browser)
  const [rec, setRec] = useState<"idle" | "recording" | "transcribing">("idle");
  const [secs, setSecs] = useState(0);
  const [err, setErr] = useState("");
  const mic = useRef<MicHandle | null>(null);
  const chunks = useRef<Int16Array[]>([]);
  const timer = useRef<ReturnType<typeof setInterval> | null>(null);
  const latest = useRef(value);                                      // the text as it is NOW, after a slow transcription
  latest.current = value;

  useEffect(() => setMicOk(canRecord()), []);

  // Focus on desktop only, so phones don't pop the keyboard unprompted. Re-focus after each answer.
  useEffect(() => {
    if (!busy && window.matchMedia("(pointer: fine)").matches) ref.current?.focus();
  }, [busy]);

  // Leaving the page while recording must release the microphone.
  useEffect(() => () => { if (timer.current) clearInterval(timer.current); mic.current?.stop(); }, []);

  // Sends audio to the backend (Gemini speech-to-text) and puts the words in the box, ready to edit or send.
  async function transcribe(file: File) {
    setRec("transcribing"); setErr("");
    try {
      const fd = new FormData(); fd.append("file", file);
      const res = await api("/stt", { method: "POST", body: fd });
      if (!res.ok) return setErr(await errorText(res));
      const { text } = await res.json();
      const before = latest.current.trim();
      onChange((before ? `${before} ${text}` : text).slice(0, MAX));
      ref.current?.focus();
    } catch {
      setErr("Couldn't reach the server. Is the backend running?");
    } finally {
      setRec("idle");
    }
  }

  async function startRecording() {
    setErr(""); chunks.current = [];
    try {
      mic.current = await startMic((pcm) => chunks.current.push(pcm));
    } catch {
      return setErr("Microphone access was blocked. Allow it in your browser's address bar, then try again.");
    }
    setRec("recording"); setSecs(0);
    let elapsed = 0;
    timer.current = setInterval(() => { setSecs(++elapsed); if (elapsed >= MAX_RECORD_SECONDS) void stopRecording(); }, 1000);
  }

  async function stopRecording() {
    if (timer.current) clearInterval(timer.current);
    timer.current = null;
    mic.current?.stop(); mic.current = null;
    const pcm = concatPcm(chunks.current); chunks.current = [];
    if (pcm.length < MIC_RATE * 0.4) { setRec("idle"); return setErr("That was too short. Press the microphone, speak, then press stop."); }
    await transcribe(new File([encodeWav(pcm)], "speech.wav", { type: "audio/wav" }));
  }

  function onAudioFile(e: React.ChangeEvent<HTMLInputElement>) {
    const f = e.target.files?.[0]; e.target.value = "";
    if (!f) return;
    if (f.size > MAX_AUDIO_MB * 1024 * 1024) return setErr(`That audio is ${(f.size / 1048576).toFixed(1)} MB. The limit is ${MAX_AUDIO_MB} MB.`);
    void transcribe(f);
  }

  const recording = rec === "recording", transcribing = rec === "transcribing";

  return (
    <>
      <motion.form layoutId="composer" layout="position" transition={{ type: "spring", stiffness: 420, damping: 38 }}
        onSubmit={onSubmit} className="composer group flex h-14 w-full items-center gap-1 rounded-full pl-5 pr-1.5 sm:h-16">
        <Search size={20} aria-hidden className="shrink-0 text-[var(--faint)] transition-colors group-focus-within:text-[var(--ink-2)]" />
        <input ref={ref} value={value} onChange={(e) => onChange(e.target.value)} maxLength={MAX}
          aria-label="Ask about your documents" placeholder={recording ? "Listening… press stop when you're done" : transcribing ? "Turning your speech into text…" : "Ask anything about your documents..."}
          className="h-full min-w-0 flex-1 bg-transparent px-3 text-[15px] text-[var(--ink)] outline-none placeholder:text-[var(--faint)] sm:text-base" />
        {value.length > MAX - 200 && <span className="mr-1 shrink-0 text-xs tabular-nums text-[var(--muted)]">{value.length}/{MAX}</span>}

        {micOk && (
          <>
            {recording && <span aria-live="polite" className="mr-1 shrink-0 text-xs tabular-nums text-[var(--red)]"><span className="sr-only">Recording </span>{clock(secs)}</span>}
            <button type="button" onClick={recording ? stopRecording : startRecording} disabled={transcribing || busy}
              aria-label={recording ? "Stop recording" : "Record a voice message"} title={recording ? "Stop and transcribe" : "Speak your question"}
              className={recording ? "focus-ring grid h-9 w-9 shrink-0 animate-pulse place-items-center rounded-full bg-[var(--red)] text-white" : roundBtn}>
              {transcribing ? <Loader2 size={17} className="animate-spin" /> : recording ? <Square size={13} fill="currentColor" /> : <Mic size={18} />}
            </button>
            <button type="button" onClick={() => fileRef.current?.click()} disabled={transcribing || recording || busy}
              aria-label="Upload an audio file" title="Transcribe an audio file" className={`${roundBtn} hidden sm:grid`}>
              <FileAudio size={18} />
            </button>
            <button type="button" onClick={onVoiceMode} disabled={busy || recording || transcribing}
              aria-label="Start a voice conversation" title="Voice mode: talk and listen" className={roundBtn}>
              <AudioLines size={19} />
            </button>
          </>
        )}
        <input ref={fileRef} type="file" accept={AUDIO_ACCEPT} className="sr-only" tabIndex={-1} aria-hidden onChange={onAudioFile} />

        <span aria-hidden className="mx-1 hidden h-6 w-px shrink-0 bg-[var(--line)] sm:block" />
        <button type="button" onClick={onUpload} aria-label="Add files" title="Add files: PDF, DOCX, TXT, images and more"
          className="focus-ring mx-1 grid h-9 w-9 shrink-0 place-items-center rounded-full border border-[var(--line-strong)] text-[var(--ink-2)] transition-colors hover:bg-[var(--hover-2)] hover:text-[var(--ink)]">
          <Plus size={19} strokeWidth={2} />
        </button>
        <motion.button type="submit" disabled={!canSend} aria-label="Send" whileTap={canSend ? { scale: 0.92 } : undefined}
          className="focus-ring grid h-10 w-10 shrink-0 place-items-center rounded-full bg-[var(--red)] text-white transition-colors hover:bg-[var(--red-hover)] disabled:bg-[var(--hover-2)] disabled:text-[var(--faint)] sm:h-11 sm:w-11">
          {busy ? <Loader2 size={18} className="animate-spin" /> : <ArrowUp size={19} strokeWidth={2.25} />}
        </motion.button>
      </motion.form>
      {err && <p role="alert" className="mt-2 px-4 text-center text-xs text-red-700">{err}</p>}
    </>
  );
}