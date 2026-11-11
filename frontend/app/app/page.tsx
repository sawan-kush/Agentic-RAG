import Link from "next/link";
import PageShell, { Section } from "@/components/page-shell";

export const metadata = { title: "Docs · Cognix" };

export default function Docs() {
  return (
    <PageShell title="Docs">
      <Section title="What Cognix does">
        <p>
          Cognix is an agentic RAG system for intelligent knowledge retrieval.
          You upload your own documents, then ask questions in plain language.
          Answers are generated from your documents and show which file they
          came from.
        </p>
      </Section>

      <Section title="How a question is answered">
        <p>
          Three AI agents work together to answer your question. You can see
          what each one did in the <b>Agent Trace</b> line above every answer
          (click it to expand).
        </p>

        <ol>
          <li>
            <b>Router</b> decides what kind of question it is: general chat, a
            question about your files (names, counts, dates), or a question
            about what is <i>inside</i> your files.
          </li>

          <li>
            <b>Retriever</b> searches your documents in two ways at once: by
            meaning (finds text that says the same thing in different words)
            and by keywords (finds exact terms like names or codes). It merges
            both result lists and keeps the best passages. Only your own
            documents are searched.
          </li>

          <li>
            <b>Verifier</b> checks the written answer against those passages.
            If it finds claims the passages don’t support, the app searches
            wider and writes the answer again once.
          </li>
        </ol>

        <p>
          The answer appears word by word as a <b>draft</b> and is checked
          immediately afterward. A green badge means the check passed. If the
          draft needed fixing, it is replaced by the corrected answer and the
          badge says so. An amber badge means the check could not confirm the
          answer, so double-check it in the source.
        </p>
      </Section>

      <Section title="Quick start">
        <ol>
          <li>Create an account or sign in.</li>

          <li>
            Press the <b>+</b> in the search bar and add your files: PDF, Word
            (DOCX), TXT, MD, CSV, or photos (PNG, JPG, WEBP, HEIC). You can pick
            several at once, drag them in, or paste a screenshot. Wait until each
            one says it is added. <b>Knowledge Base</b> in the sidebar shows
            everything you have added.
          </li>

          <li>
            Ask a question. Follow-up questions work too (“and what about the
            second one?”).
          </li>

          <li>
            Click a file name under an answer to open the source document.
          </li>

          <li>
            Use the sidebar to switch between saved chats, and{" "}
            <b>New Chat</b> to start fresh.
          </li>
        </ol>
      </Section>

      <Section title="Photos and voice">
        <ul>
          <li>
            <b>Ask about your photos:</b> an AI looks at every photo you add and
            describes what it shows: the place, landmarks, objects, people’s
            appearance and any text. So you can add a photo of yourself in front
            of Hawa Mahal and ask “where was this taken?” or “what am I
            wearing?”, even though the picture has no words in it. It describes
            people but never names someone from their face.
          </li>

          <li>
            <b>Speak your question:</b> press the microphone in the chat box,
            talk, then press stop. Your words appear in the box so you can edit
            them before sending. The audio-file button transcribes a recording
            instead.
          </li>

          <li>
            <b>Listen to an answer:</b> press <b>Listen</b> under any answer to
            have it read aloud.
          </li>

          <li>
            <b>Voice mode:</b> press the sound-wave button to talk with the
            assistant hands-free. It answers out loud from your documents, you
            can interrupt it, and the conversation is saved in your chat history.
          </li>

          <li>
            Voice features need microphone permission in your browser and use
            Google Gemini, so heavy use can hit the free usage limits.
          </li>
        </ul>
      </Section>

      <Section title="Limits">
        <ul>
          <li>
            Up to <b>20 documents</b> per account, <b>10 MB</b> per file.
          </li>

          <li>
            Supported types: <b>PDF, DOCX, TXT, MD, CSV, PNG, JPG, WEBP, HEIC</b>.
          </li>

          <li>
            Photos and scanned PDFs take a few seconds to add while the AI looks
            at them. Very long scans may be only partly read, and a photo can
            only answer what is visible in it. Word files are read as text:
            pictures inside them are not.
          </li>

          <li>
            The app runs on free AI services, so if you ask many questions
            quickly you may be asked to try again in a minute.
          </li>
        </ul>
      </Section>

      <Section title="Managing your data">
        <ul>
          <li>
            The bin icon next to a document deletes the file, its text, and its
            search entries.
          </li>

          <li>
            The bin icon next to a chat in the sidebar deletes it. See{" "}
            <Link href="/privacy" className="underline">
              Privacy
            </Link>{" "}
            for details.
          </li>
        </ul>
      </Section>
    </PageShell>
  );
}