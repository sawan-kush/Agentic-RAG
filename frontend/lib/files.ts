// Which files can be added to the knowledge base. The backend (backend/app/ingestion.py) is the real check and runs
// again on every upload; this copy only exists so people get an instant, readable answer before anything is sent.

export const MAX_MB = 10;      // per file
export const MAX_DOCS = 20;    // per account

export const DOCUMENT_EXTENSIONS = [".pdf", ".docx", ".txt", ".md", ".csv"];
export const IMAGE_EXTENSIONS = [".png", ".jpg", ".jpeg", ".webp", ".heic", ".heif"];  // understood by an AI vision model
export const SUPPORTED_EXTENSIONS = [...DOCUMENT_EXTENSIONS, ...IMAGE_EXTENSIONS];
export const SUPPORTED_LABEL = "PDF, DOCX, TXT, MD, CSV, PNG, JPG, WEBP or HEIC";

export const extensionOf = (name: string) => { const i = name.lastIndexOf("."); return i < 0 ? "" : name.slice(i).toLowerCase(); };
export const isImageFile = (name: string) => IMAGE_EXTENSIONS.includes(extensionOf(name));

/** A message saying why this file can't be added, or null if it looks fine. */
export function fileProblem(f: File): string | null {
  if (!SUPPORTED_EXTENSIONS.includes(extensionOf(f.name))) return `Only ${SUPPORTED_LABEL} files are supported.`;
  if (f.size === 0) return "That file is empty.";
  if (f.size > MAX_MB * 1024 * 1024) return `That file is ${(f.size / 1048576).toFixed(1)} MB. The limit is ${MAX_MB} MB.`;
  return null;
}