export type Trace = { agent: string; detail: string; ms: number };
// One entry under an answer. Documents have a docId. The optional tools add: web pages (url), the SQL that was run (sql),
// and files / charts made by the Python tool (artifactId). Entries without `kind` are documents (the original shape).
export type Source = {
  docId?: string; fileName: string; kind?: "doc" | "web" | "sql" | "artifact";
  url?: string; sql?: string; artifactId?: string; mime?: string; inline?: boolean; size?: number;
};

export type Msg = {
  role: "user" | "ai"; text: string;
  sources?: Source[]; trace?: Trace[];
  verified?: boolean | null;  // undefined = still working, true/false = verifier result, null = no verifier ran
  corrected?: boolean;        // true if the draft was replaced by a re-checked answer
};

export type Conv = { id: string; title: string; updated_at: string };