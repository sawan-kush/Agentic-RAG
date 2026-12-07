import "./globals.css";
import Script from "next/script";
import { Instrument_Serif, Inter } from "next/font/google";
import ThemeProvider from "@/components/theme-provider";

const display = Instrument_Serif({ subsets: ["latin"], weight: "400", style: ["normal", "italic"], variable: "--font-display" });
const body = Inter({ subsets: ["latin"], variable: "--font-body" });

export const metadata = {
  title: "Cognix · Agentic RAG for intelligent knowledge retrieval",
  description: "Cognix is an agentic RAG system for intelligent knowledge retrieval. Ask questions across your own documents and get answers checked against the source.",
};

const themeBootstrap = `(() => {
  try {
    const saved = window.localStorage.getItem("cognix-theme");
    document.documentElement.dataset.theme = saved === "dark" ? "dark" : "light";
  } catch {
    document.documentElement.dataset.theme = "light";
  }
})();`;

export default function Root({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" suppressHydrationWarning className={`${display.variable} ${body.variable}`}>
      <body>
        <Script id="cognix-theme-bootstrap" strategy="beforeInteractive" dangerouslySetInnerHTML={{ __html: themeBootstrap }} />
        <ThemeProvider>{children}</ThemeProvider>
      </body>
    </html>
  );
}