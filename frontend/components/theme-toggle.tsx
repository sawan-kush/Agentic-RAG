"use client";

import { Moon, Sun } from "lucide-react";
import { useTheme } from "./theme-provider";

type Props = { className?: string };

export default function ThemeToggle({ className = "" }: Props) {
  const { theme, setTheme, ready } = useTheme();
  const nextTheme = theme === "dark" ? "light" : "dark";

  return (
    <button
      type="button"
      disabled={!ready}
      onClick={() => setTheme(nextTheme)}
      aria-label={ready ? `Switch to ${nextTheme} mode` : "Loading theme preference"}
      aria-pressed={theme === "dark"}
      title={ready ? `Switch to ${nextTheme} mode` : "Loading theme preference"}
      className={`focus-ring grid h-9 w-9 shrink-0 place-items-center rounded-full border border-[var(--line)] bg-[var(--panel)] text-[var(--muted)] shadow-[var(--shadow-sm)] transition-colors hover:bg-[var(--hover)] hover:text-[var(--ink)] disabled:cursor-default disabled:opacity-70 ${className}`}
    >
      {!ready ? <span aria-hidden className="h-4 w-4" /> : theme === "dark" ? <Sun size={17} /> : <Moon size={17} />}
    </button>
  );
}