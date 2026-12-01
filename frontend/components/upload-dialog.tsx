"use client";
import { useEffect, useRef, useState } from "react";
import { AlertCircle, Check, FileText, Globe, Image as ImageIcon, Library, Loader2, Upload, X } from "lucide-react";
import { AnimatePresence, motion } from "framer-motion";
import { api, errorText } from "@/lib/api";
import { fileProblem, isImageFile, MAX_MB, SUPPORTED_EXTENSIONS } from "@/lib/files";

type Item = { id: number; name: string; photo: boolean; status: "queued" | "working" | "done" | "error"; note: string };

const TYPES = ["PDF", "DOCX", "TXT", "MD", "CSV", "PNG", "JPG", "WEBP", "HEIC"];

// The "+" button's upload window. Pick, drag in, or paste several files at once. They are added to the knowledge base
// one after another (each can take a few seconds, and this keeps us gentle on the AI's rate limits).
export default function UploadDialog({ open, onClose, onOpenKb }: { open: boolean; onClose: () => void; onOpenKb: () => void }) {
  const [items, setItems] = useState<Item[]>([]);
  const [dragging, setDragging] = useState(false);
  const queue = useRef<{ id: number; file: File }[]>([]);
  const running = useRef(false);
  const nextId = useRef(1);
  const picker = useRef<HTMLInputElement>(null);
  const chooseBtn = useRef<HTMLButtonElement>(null);
  const onCloseRef = useRef(onClose);   // the newest onClose, without re-running the effect below on every render
  onCloseRef.current = onClose;
  // "Import a web page": only offered when the backend has web scraping switched on (ENABLE_WEB_SCRAPE=true).
  const [webOn, setWebOn] = useState(false);
  const [maxPages, setMaxPages] = useState(10);
  const [webUrl, setWebUrl] = useState("");
  const [crawl, setCrawl] = useState(false);
  const [importing, setImporting] = useState(false);

  const update = (id: number, patch: Partial<Item>) => setItems((all) => all.map((i) => (i.id === id ? { ...i, ...patch } : i)));

  async function pump() {
    if (running.current) return;       // a worker is already going through the queue
    running.current = true;
    try {
      for (let job = queue.current.shift(); job; job = queue.current.shift()) {
        update(job.id, { status: "working" });
        try {
          const fd = new FormData(); fd.append("file", job.file);
          const res = await api("/ingest", { method: "POST", body: fd });
          if (!res.ok) { update(job.id, { status: "error", note: await errorText(res) }); continue; }  // e.g. rate limit, 20-document limit
          const r = await res.json();
          update(job.id, { status: "done", note: r.vision ? "Photo analyzed" : r.ocr ? "Text recognised" : "Added" });
        } catch {
          update(job.id, { status: "error", note: "Couldn't reach the server. Is the backend running?" });
        }
      }
    } finally {
      running.current = false;
    }
  }

  function add(files: Iterable<File>) {
    const fresh: Item[] = [];
    for (const f of files) {
      const id = nextId.current++;
      const problem = fileProblem(f);   // wrong type / empty / too big: shown in the list, nothing is sent
      fresh.push({ id, name: f.name, photo: isImageFile(f.name), status: problem ? "error" : "queued", note: problem ?? "Waiting…" });
      if (!problem) queue.current.push({ id, file: f });
    }
    if (!fresh.length) return;
    setItems((all) => [...all, ...fresh]);
    void pump();
  }

  async function importUrl(e: React.FormEvent) {
    e.preventDefault();
    const url = webUrl.trim();
    if (!url || importing) return;
    const id = nextId.current++;
    setItems((all) => [...all, { id, name: url, photo: false, status: "working", note: "" }]);
    setImporting(true);
    try {
      const res = await api(crawl ? "/web/crawl" : "/web/scrape", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(crawl ? { url, max_pages: maxPages, index: true } : { url, index: true }) });
      if (!res.ok) { update(id, { status: "error", note: await errorText(res) }); return; }   // blocked address, robots.txt, 20-document limit ...
      const r = await res.json();
      update(id, { status: "done", note: r.indexed?.already ? "Already in your knowledge base" : crawl ? `${r.pages?.length ?? 0} pages added as one document` : "Page added" });
      setWebUrl("");
    } catch {
      update(id, { status: "error", note: "Couldn't reach the server. Is the backend running?" });
    } finally {
      setImporting(false);
    }
  }

  useEffect(() => {
    if (!open) return;
    api("/tools").then((r) => (r.ok ? r.json() : null)).then((t) => { setWebOn(!!t?.web_scrape); if (t?.crawl_max_pages) setMaxPages(t.crawl_max_pages); }).catch(() => setWebOn(false));
    chooseBtn.current?.focus();
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onCloseRef.current(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  const working = items.some((i) => i.status === "working" || i.status === "queued");
  const done = items.filter((i) => i.status === "done").length, failed = items.filter((i) => i.status === "error").length;
  const label = (i: Item) => (i.status === "working" ? (i.photo ? "Looking at the photo…" : "Reading and indexing…") : i.note);

  return (
    <AnimatePresence>
      {open && (
        <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }} transition={{ duration: 0.15 }}
          className="fixed inset-0 z-50 grid place-items-center bg-black/30 p-4 backdrop-blur-sm" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
          <motion.div role="dialog" aria-modal="true" aria-label="Add files"
            initial={{ opacity: 0, y: 12, scale: 0.98 }} animate={{ opacity: 1, y: 0, scale: 1 }} exit={{ opacity: 0, y: 8 }} transition={{ duration: 0.18 }}
            onPaste={(e) => { const f = Array.from(e.clipboardData.files); if (f.length) { e.preventDefault(); add(f); } }}
            className="flex max-h-[88dvh] w-full max-w-lg flex-col rounded-2xl border border-[var(--line)] bg-[var(--panel)] p-5 shadow-2xl sm:p-6">
            <div className="flex items-start gap-3">
              <div className="min-w-0 flex-1">
                <h2 className="text-lg font-medium tracking-tight">Add files</h2>
                <p className="mt-0.5 text-sm text-[var(--muted)]">They join your knowledge base, so you can ask about them.</p>
              </div>
              <button onClick={onClose} aria-label="Close" className="focus-ring -mr-1 grid h-8 w-8 shrink-0 place-items-center rounded-full text-[var(--muted)] hover:bg-[var(--hover-2)]"><X size={18} /></button>
            </div>

            <div onDragOver={(e) => { e.preventDefault(); setDragging(true); }} onDragLeave={() => setDragging(false)}
              onDrop={(e) => { e.preventDefault(); setDragging(false); add(Array.from(e.dataTransfer.files)); }}
              className={`mt-4 rounded-xl border-2 border-dashed px-5 py-7 text-center transition-colors ${dragging ? "border-[var(--red)] bg-[var(--red-soft)]" : "border-[var(--line-strong)]"}`}>
              <Upload size={26} aria-hidden className="mx-auto text-[var(--muted)]" />
              <p className="mt-3 text-sm font-medium">{dragging ? "Drop to add" : "Drag files here"}</p>
              <p className="mt-0.5 text-xs text-[var(--muted)]">or paste a screenshot</p>
              <button ref={chooseBtn} type="button" onClick={() => picker.current?.click()}
                className="focus-ring mt-4 h-10 rounded-full bg-[var(--red)] px-5 text-sm font-medium text-white transition-colors hover:bg-[var(--red-hover)]">Choose files</button>
              <input ref={picker} type="file" multiple accept={SUPPORTED_EXTENSIONS.join(",")} className="sr-only" tabIndex={-1} aria-label="Choose files to add"
                onChange={(e) => { add(Array.from(e.target.files ?? [])); e.target.value = ""; }} />
              <div className="mt-4 flex flex-wrap justify-center gap-1.5" aria-label="Supported file types">
                {TYPES.map((t) => <span key={t} className="rounded-md bg-[var(--hover-2)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--muted)]">{t}</span>)}
              </div>
              <p className="mt-2 text-xs text-[var(--faint)]">Up to {MAX_MB} MB each. Photos are described by AI, so you can ask what is in them, even when they contain no text.</p>
            </div>

            {webOn && (
              <form onSubmit={importUrl} className="mt-3 rounded-xl border border-[var(--line)] p-3">
                <label htmlFor="web-url" className="flex items-center gap-1.5 text-sm font-medium"><Globe size={14} aria-hidden className="text-[var(--muted)]" />Import a web page</label>
                <div className="mt-2 flex gap-2">
                  <input id="web-url" type="url" inputMode="url" value={webUrl} onChange={(e) => setWebUrl(e.target.value)} placeholder="https://example.com/article"
                    className="focus-ring h-9 min-w-0 flex-1 rounded-lg border border-[var(--line-strong)] bg-transparent px-3 text-sm" />
                  <button type="submit" disabled={!webUrl.trim() || importing}
                    className="focus-ring h-9 shrink-0 rounded-full bg-[var(--red)] px-4 text-sm font-medium text-white transition-colors hover:bg-[var(--red-hover)] disabled:opacity-50">{importing ? "Importing…" : "Import"}</button>
                </div>
                <label className="mt-2 flex items-center gap-2 text-xs text-[var(--muted)]">
                  <input type="checkbox" checked={crawl} onChange={(e) => setCrawl(e.target.checked)} />
                  Also read linked pages on the same site (up to {maxPages}, follows robots.txt)
                </label>
              </form>
            )}

            {items.length > 0 && (
              <ul aria-label="Files" className="scroll-thin mt-4 max-h-56 space-y-1.5 overflow-y-auto">
                {items.map((i) => (
                  <li key={i.id} className="flex items-center gap-3 rounded-lg border border-[var(--line)] px-3 py-2">
                    <span aria-hidden className="shrink-0 text-[var(--muted)]">{i.photo ? <ImageIcon size={16} /> : <FileText size={16} />}</span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm">{i.name}</span>
                      <span className={`block text-xs ${i.status === "error" ? "text-red-700" : "text-[var(--muted)]"}`} role={i.status === "error" ? "alert" : undefined}>{label(i)}</span>
                    </span>
                    {i.status === "working" && <Loader2 size={16} aria-hidden className="shrink-0 animate-spin text-[var(--muted)]" />}
                    {i.status === "done" && <Check size={16} aria-hidden className="shrink-0 text-emerald-600" />}
                    {i.status === "error" && <AlertCircle size={16} aria-hidden className="shrink-0 text-red-600" />}
                  </li>
                ))}
              </ul>
            )}

            <div className="mt-5 flex flex-wrap items-center gap-3">
              <button onClick={() => { onOpenKb(); onClose(); }} className="focus-ring inline-flex h-9 items-center gap-1.5 rounded-full px-3 text-[13px] text-[var(--muted)] hover:bg-[var(--hover-2)] hover:text-[var(--ink)]">
                <Library size={14} />Open knowledge base
              </button>
              <span aria-live="polite" className="ml-auto text-xs text-[var(--muted)]">
                {items.length > 0 && (working ? "Working…" : `${done} added${failed ? ` · ${failed} failed` : ""}`)}
              </span>
              {items.length > 0 && !working && (
                <button onClick={() => setItems([])} className="focus-ring h-9 rounded-full px-3 text-[13px] text-[var(--muted)] hover:bg-[var(--hover-2)]">Clear list</button>
              )}
              <button onClick={onClose} className="focus-ring h-9 rounded-full border border-[var(--line-strong)] px-4 text-sm hover:bg-[var(--hover-2)]">Done</button>
            </div>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}