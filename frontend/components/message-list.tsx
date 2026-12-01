"use client";
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { Database, FileText, Globe, Loader2, Square, Volume2 } from "lucide-react";
import { motion } from "framer-motion";
import type { Msg, Source } from "./chat-types";
import ArtifactView from "./artifact-view";
import { speak, speechState, stopSpeaking, subscribe, type SpeechState } from "@/lib/speech";
import { AgentStatus, VerificationBadge } from "./agent-status";
import { LogoMark } from "./logo";

function SourceButton({ name, onClick }: { name: string; onClick: () => void }) {
  return (
    <button onClick={onClick} title={`Open ${name}`}
      className="focus-ring inline-flex max-w-[240px] items-center gap-1.5 rounded-md border border-[var(--line)] bg-[var(--panel)] px-2.5 py-1 text-xs text-[var(--ink-2)] transition-colors hover:border-[var(--line-strong)] hover:bg-[var(--panel-2)] hover:text-[var(--ink)]">
      <FileText size={12} className="shrink-0 text-[var(--red)]" /><span className="truncate">{name}</span>
    </button>
  );
}

const chip = "focus-ring inline-flex max-w-[260px] items-center gap-1.5 rounded-md border border-[var(--line)] bg-[var(--panel)] px-2.5 py-1 text-xs text-[var(--ink-2)] transition-colors hover:border-[var(--line-strong)] hover:bg-[var(--panel-2)] hover:text-[var(--ink)]";

// A web page the answer used. The number matches the [1], [2] ... the answer cites. Only http(s) links are ever made clickable.
function WebSource({ n, s }: { n: number; s: Source }) {
  const safe = !!s.url && /^https?:\/\//i.test(s.url);
  const body = <><Globe size={12} className="shrink-0 text-[var(--red)]" /><span className="truncate">[{n}] {s.fileName}</span></>;
  return safe
    ? <a href={s.url} target="_blank" rel="noopener noreferrer" title={s.url} className={chip}>{body}</a>
    : <span className={chip}>{body}</span>;
}

// Reads the answer aloud (Gemini text-to-speech). Only one answer plays at a time; pressing it again stops it.
function ListenButton({ id, text }: { id: string; text: string }) {
  const state = useSyncExternalStore(subscribe, () => speechState(id), () => "idle" as SpeechState);
  const [err, setErr] = useState("");
  async function toggle() {
    if (state !== "idle") return stopSpeaking();
    setErr("");
    const problem = await speak(id, text);
    if (problem) setErr(problem);
  }
  return (
    <div className="mt-3 flex flex-wrap items-center gap-2">
      <button onClick={toggle} aria-label={state === "idle" ? "Listen to this answer" : "Stop listening"}
        title={state === "idle" ? "Read this answer aloud" : "Stop"}
        className="focus-ring inline-flex h-8 items-center gap-1.5 rounded-full px-2.5 text-xs text-[var(--muted)] transition-colors hover:bg-[var(--hover-2)] hover:text-[var(--ink)]">
        {state === "loading" ? <Loader2 size={14} className="animate-spin" /> : state === "playing" ? <Square size={12} fill="currentColor" /> : <Volume2 size={14} />}
        {state === "loading" ? "Preparing audio…" : state === "playing" ? "Stop" : "Listen"}
      </button>
      {err && <span role="alert" className="text-xs text-red-700">{err}</span>}
    </div>
  );
}

function MessageBubble({ id, m, last, busy, onOpenSource }: { id: string; m: Msg; last: boolean; busy: boolean; onOpenSource: (docId: string) => void }) {
  if (m.role === "user") {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ duration: 0.15 }} className="flex justify-end">
        <p className="max-w-[85%] whitespace-pre-wrap break-words rounded-2xl rounded-br-md border border-[var(--line)] bg-[var(--panel)] px-4 py-2.5 shadow-[var(--shadow-sm)] text-[15px] leading-6 sm:max-w-[75%]">{m.text}</p>
      </motion.div>
    );
  }

  const working = last && busy;
  const artifacts = (m.sources ?? []).filter((s) => s.kind === "artifact");   // charts and files from the Python tool
  const refs = (m.sources ?? []).filter((s) => s.kind !== "artifact");
  const webNumber = (s: Source) => refs.filter((r) => r.kind === "web").indexOf(s) + 1;   // same numbering as the [n] in the answer
  // The draft is on screen but the verifier hasn't finished yet.
  const checking = working && m.verified === undefined && !!m.text && !!m.trace?.some((t) => t.agent === "Retriever");

  return (
    <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ duration: 0.15 }} className="flex gap-3.5">
      <span aria-hidden className="mt-0.5 grid h-7 w-7 shrink-0 place-items-center rounded-lg border border-[var(--line)] bg-[var(--panel)] shadow-[var(--shadow-sm)]"><LogoMark size={15} /></span>
      <div className="min-w-0 flex-1">
        <AgentStatus trace={m.trace ?? []} active={working} />
        <p className="whitespace-pre-wrap break-words text-[15px] leading-7 text-[var(--ink-2)] sm:max-w-[68ch]">
          {m.text || (working ? <span className="animate-pulse text-[var(--muted)]">Working…</span> : "")}
        </p>
        {(checking || m.verified === true || m.verified === false) && (
          <div className="mt-4"><VerificationBadge verified={m.verified} corrected={m.corrected} checking={checking} /></div>
        )}
        {artifacts.length ? <ArtifactView items={artifacts} /> : null}
        {refs.length ? (
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <span className="text-xs text-[var(--faint)]">Sources</span>
            {refs.map((s, i) => s.kind === "web"
              ? <WebSource key={s.url ?? i} n={webNumber(s)} s={s} />
              : s.kind === "sql"
                ? <span key={`sql-${i}`} title={s.sql} className={chip}><Database size={12} className="shrink-0 text-[var(--red)]" /><span className="truncate">{s.fileName}</span></span>
                : s.docId ? <SourceButton key={s.docId} name={s.fileName} onClick={() => onOpenSource(s.docId!)} /> : null)}
          </div>
        ) : null}
        {!working && m.text ? <ListenButton id={id} text={m.text} /> : null}
      </div>
    </motion.div>
  );
}

export default function MessageList({ msgs, busy, visible, onOpenSource }: { msgs: Msg[]; busy: boolean; visible: boolean; onOpenSource: (docId: string) => void }) {
  const endRef = useRef<HTMLDivElement>(null);
  // Keep the newest text in view while the answer streams in (and when coming back from another view).
  useEffect(() => { if (visible) endRef.current?.scrollIntoView({ block: "end" }); }, [msgs, visible]);

  return (
    <div className="scroll-thin min-h-0 flex-1 overflow-y-auto" aria-live="polite">
      <div className="mx-auto w-full max-w-3xl space-y-9 px-4 py-8 sm:px-6">
        {msgs.map((m, i) => <MessageBubble key={i} id={`msg-${i}`} m={m} last={i === msgs.length - 1} busy={busy} onOpenSource={onOpenSource} />)}
        <div ref={endRef} />
      </div>
    </div>
  );
}