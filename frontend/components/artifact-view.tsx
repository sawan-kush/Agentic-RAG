"use client";
import { useEffect, useState } from "react";
import { Download, FileText, ImageOff, Loader2 } from "lucide-react";
import { api } from "@/lib/api";
import type { Source } from "./chat-types";

// Files and charts made by the Python sandbox. They live in the private Supabase bucket, so the browser can't use a plain
// URL: it asks the backend (with the login token) and turns the answer into a local blob.
async function fetchBlob(a: Source): Promise<Blob> {
  const res = await api(`/artifacts/${a.artifactId}?name=${encodeURIComponent(a.fileName)}`);
  if (!res.ok) throw new Error(String(res.status));
  return res.blob();
}

function save(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url; link.download = name; link.click();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

const btn = "focus-ring inline-flex h-8 items-center gap-1.5 rounded-md border border-[var(--line)] bg-[var(--panel)] px-2.5 text-xs text-[var(--ink-2)] transition-colors hover:border-[var(--line-strong)] hover:bg-[var(--panel-2)]";

function ImageArtifact({ a }: { a: Source }) {
  const [src, setSrc] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let url: string | null = null, gone = false;
    fetchBlob(a).then((b) => { if (gone) return; url = URL.createObjectURL(b); setSrc(url); }).catch(() => { if (!gone) setFailed(true); });
    return () => { gone = true; if (url) URL.revokeObjectURL(url); };
  }, [a.artifactId]);  // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <figure className="overflow-hidden rounded-xl border border-[var(--line)] bg-[var(--preview-bg)]">
      <div className="grid min-h-24 place-items-center p-2">
        {failed ? <span className="inline-flex items-center gap-2 text-xs text-[var(--muted)]"><ImageOff size={14} />Couldn't load this image</span>
          : src ? <img src={src} alt={`Chart: ${a.fileName}`} className="max-h-[420px] w-auto max-w-full" />
          : <Loader2 size={18} aria-label="Loading chart" className="animate-spin text-[var(--muted)]" />}
      </div>
      <figcaption className="flex items-center justify-between gap-2 border-t border-[var(--line)] bg-[var(--panel)] px-3 py-1.5 text-xs text-[var(--muted)]">
        <span className="truncate">{a.fileName}</span>
        <button type="button" onClick={() => fetchBlob(a).then((b) => save(b, a.fileName)).catch(() => setFailed(true))} className={btn}><Download size={12} />Download</button>
      </figcaption>
    </figure>
  );
}

function FileArtifact({ a }: { a: Source }) {
  const [busy, setBusy] = useState(false);
  return (
    <button type="button" disabled={busy} className={btn} title={`Download ${a.fileName}`}
      onClick={async () => { setBusy(true); try { save(await fetchBlob(a), a.fileName); } finally { setBusy(false); } }}>
      {busy ? <Loader2 size={12} className="animate-spin" /> : <FileText size={12} className="text-[var(--red)]" />}
      <span className="max-w-[200px] truncate">{a.fileName}</span><Download size={12} />
    </button>
  );
}

export default function ArtifactView({ items }: { items: Source[] }) {
  const images = items.filter((a) => a.inline && a.artifactId), files = items.filter((a) => !a.inline && a.artifactId);
  return (
    <div className="mt-4 space-y-3 sm:max-w-[68ch]">
      {images.map((a) => <ImageArtifact key={a.artifactId} a={a} />)}
      {files.length > 0 && <div className="flex flex-wrap gap-2">{files.map((a) => <FileArtifact key={a.artifactId} a={a} />)}</div>}
    </div>
  );
}