import Link from "next/link";
import Logo from "./logo";
import ThemeToggle from "./theme-toggle";

// Top navigation for the public pages (home, docs, privacy, status).
export default function SiteHeader() {
  const link = "rounded-full px-3.5 py-2 text-sm text-[var(--muted)] transition-colors hover:bg-[var(--hover)] hover:text-[var(--ink)]";
  return (
    <header className="sticky top-0 z-30 border-b border-[var(--line-soft)] backdrop-blur" style={{ background: "var(--header-bg)" }}>
      <div className="mx-auto flex h-16 max-w-6xl items-center justify-between gap-3 px-4 sm:gap-4 sm:px-6">
        <Link href="/" aria-label="Cognix home" className="rounded-lg focus-ring"><Logo /></Link>
        <nav aria-label="Main" className="hidden items-center gap-1 md:flex">
          <Link href="/#features" className={link}>Features</Link>
          <Link href="/#how" className={link}>How it works</Link>
          <Link href="/docs" className={link}>Docs</Link>
          <Link href="/status" className={link}>Status</Link>
        </nav>
        <div className="flex items-center gap-1 sm:gap-2">
          <ThemeToggle />
          <Link href="/auth" className="whitespace-nowrap rounded-full px-2.5 py-2 text-sm font-medium text-[var(--ink-2)] sm:px-3.5 transition-colors hover:bg-[var(--hover)] focus-ring">Sign in</Link>
          <Link href="/auth?mode=signup" className="whitespace-nowrap rounded-full bg-[var(--button-bg)] px-3.5 py-2 sm:px-4 text-sm font-medium text-[var(--button-fg)] transition-colors hover:bg-[var(--button-hover)] focus-ring">Get started</Link>
        </div>
      </div>
    </header>
  );
}