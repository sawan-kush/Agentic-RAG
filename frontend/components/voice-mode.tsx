"use client";
import { useEffect, useRef, useState } from "react";
import { Loader2, Mic, MicOff, PhoneOff, Search, Volume2, X } from "lucide-react";
import { AnimatePresence, motion } from "framer-motion";
import { VoiceSession, type VoiceState } from "@/lib/voice";
import { LogoMark } from "./logo";

const STATUS: Record<VoiceState, string> = {
  connecting: "Connecting…",
  listening: "Listening…",
  searching: "Searching your documents…",
  speaking: "Speaking…",
  error: "Voice mode stopped",
  ended: "Ended",
};

// A full-screen voice conversation (speech in, speech out). It opens its own session, shows live captions of what
// was said, and calls onClose(id) when you end it. `id` is the saved conversation to show in the chat, if any.
export default function VoiceMode({ open, conversationId, onClose }: {
  open: boolean; conversationId: string | null; onClose: (savedConversationId: string | null) => void;
}) {
  const [state, setState] = useState<VoiceState>("connecting");
  const [error, setError] = useState("");
  const [muted, setMuted] = useState(false);
  const [lines, setLines] = useState({ user: "", ai: "" });
  const [level, setLevel] = useState(0);
  const [attempt, setAttempt] = useState(0);        // "Try again" bumps this to start a fresh session
  const session = useRef<VoiceSession | null>(null);
  const saved = useRef<string | null>(null);        // the conversation this voice chat was saved into
  const endRef = useRef<HTMLButtonElement>(null);
  const onCloseRef = useRef(onClose);               // always the newest onClose, even inside the Escape-key listener
  onCloseRef.current = onClose;

  useEffect(() => { if (open) saved.current = null; }, [open]);

  useEffect(() => {
    if (!open) return;
    setState("connecting"); setError(""); setMuted(false); setLevel(0);
    const s = new VoiceSession({
      onState: setState,
      onError: setError,
      onSaved: (id) => { saved.current = id; },
      onLevel: setLevel,
      onCaption: (role, text, startsNewLine) => setLines((l) => {
        if (role === "user" && startsNewLine) return { user: text, ai: "" };   // a new question: clear the previous answer
        return { ...l, [role]: startsNewLine ? text : l[role] + text };
      }),
    }, saved.current ?? conversationId);       // after "Try again" we continue the same conversation
    session.current = s;
    void s.start();
    return () => { s.stop(); session.current = null; };
  }, [open, attempt]);                          // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!open) return;
    endRef.current?.focus();
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") end(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);                                   // eslint-disable-line react-hooks/exhaustive-deps

  function end() { session.current?.stop(); onCloseRef.current(saved.current); setLines({ user: "", ai: "" }); }
  function toggleMute() { const next = !muted; setMuted(next); session.current?.setMuted(next); }

  const failed = state === "error";
  const Icon = failed ? X : state === "searching" ? Search : state === "speaking" ? Volume2 : muted ? MicOff : state === "connecting" ? Loader2 : Mic;

  return (
    <AnimatePresence>
      {open && (
        <motion.div role="dialog" aria-modal="true" aria-label="Voice mode"
          initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }} transition={{ duration: 0.18 }}
          className="fixed inset-0 z-50 flex flex-col items-center justify-between bg-[var(--bg)] px-6 pb-[max(2.5rem,env(safe-area-inset-bottom))] pt-6 text-[var(--ink)]">
          <div aria-hidden className="pointer-events-none absolute inset-x-0 top-0 h-[460px]"
            style={{ background: "radial-gradient(55% 60% at 50% 0%, var(--red-soft), transparent 70%)" }} />

          <header className="relative flex w-full max-w-3xl items-center gap-2.5">
            <span aria-hidden className="grid h-7 w-7 place-items-center rounded-lg border border-[var(--line)] bg-[var(--panel)]"><LogoMark size={15} /></span>
            <div className="min-w-0">
              <h2 className="text-sm font-medium">Voice mode</h2>
              <p className="text-xs text-[var(--muted)]">Ask about your documents out loud</p>
            </div>
          </header>

          <div className="relative flex flex-col items-center gap-8">
            {/* The orb swells with the loudness of whoever is talking: you, or the assistant. */}
            <div className="relative grid h-60 w-60 place-items-center">
              <motion.span aria-hidden className="absolute inset-0 rounded-full bg-[var(--red-soft)]"
                animate={{ scale: 1 + level * 0.5, opacity: 0.6 + level * 0.4 }} transition={{ type: "spring", stiffness: 170, damping: 18 }} />
              <motion.span aria-hidden className="absolute inset-9 rounded-full bg-[var(--red)] opacity-15"
                animate={{ scale: 1 + level * 0.3 }} transition={{ type: "spring", stiffness: 220, damping: 20 }} />
              {state === "searching" && <span aria-hidden className="absolute inset-12 animate-spin rounded-full border-2 border-transparent border-t-[var(--red)]" />}
              <span className={`relative grid h-24 w-24 place-items-center rounded-full shadow-lg ${failed ? "bg-[var(--button-bg)] text-[var(--button-fg)]" : "bg-[var(--red)] text-white"}`}>
                <Icon size={34} className={state === "connecting" ? "animate-spin" : ""} />
              </span>
            </div>

            <div className="text-center" aria-live="polite">
              <p className="text-base font-medium">{muted && state === "listening" ? "Muted" : STATUS[state]}</p>
              {failed && <p role="alert" className="mx-auto mt-2 max-w-sm text-sm text-red-700">{error}</p>}
            </div>

            <div className="min-h-[6.5rem] w-full max-w-xl space-y-2 text-center">
              {lines.user && <p className="line-clamp-2 text-sm text-[var(--muted)]"><span className="sr-only">You said: </span>{lines.user}</p>}
              {lines.ai && <p className="line-clamp-4 text-[15px] leading-6 text-[var(--ink-2)]"><span className="sr-only">Assistant: </span>{lines.ai}</p>}
            </div>
          </div>

          <div className="relative flex items-center gap-5">
            {failed ? (
              <button onClick={() => setAttempt((n) => n + 1)}
                className="focus-ring h-12 rounded-full bg-[var(--red)] px-6 text-sm font-medium text-white hover:bg-[var(--red-hover)]">Try again</button>
            ) : (
              <button onClick={toggleMute} aria-pressed={muted} aria-label={muted ? "Unmute microphone" : "Mute microphone"} disabled={state === "connecting"}
                className="focus-ring grid h-14 w-14 place-items-center rounded-full border border-[var(--line-strong)] bg-[var(--panel)] text-[var(--ink-2)] transition-colors hover:bg-[var(--hover-2)] disabled:opacity-50">
                {muted ? <MicOff size={22} /> : <Mic size={22} />}
              </button>
            )}
            <button ref={endRef} onClick={end} aria-label="End voice conversation" title="End (Esc)"
              className="focus-ring grid h-14 w-14 place-items-center rounded-full bg-[var(--red)] text-white transition-colors hover:bg-[var(--red-hover)]">
              <PhoneOff size={22} />
            </button>
          </div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}