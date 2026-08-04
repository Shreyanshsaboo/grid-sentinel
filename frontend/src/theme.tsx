/** Theme state.
 *
 * The rule is: follow the operating system until the operator overrides it,
 * then remember the override. Someone who set their laptop to auto-switch at
 * sunset gets that for free; someone who deliberately picked light at 2 a.m.
 * gets to keep it, and a re-render (or a reload) never argues with them.
 *
 * The actual colours live in index.css keyed off `<html data-theme>`; this file
 * only decides which of the two is on. `applyTheme` is exported because
 * index.html runs the same logic inline before first paint to avoid a flash of
 * the wrong theme.
 */
import { createContext, useCallback, useContext, useEffect, useState } from "react";

export type Theme = "dark" | "light";

export const THEME_STORAGE_KEY = "grid-sentinel:theme";

function systemTheme(): Theme {
  return window.matchMedia?.("(prefers-color-scheme: light)").matches ? "light" : "dark";
}

/** The operator's explicit choice, if they have made one. */
function storedTheme(): Theme | null {
  try {
    const v = localStorage.getItem(THEME_STORAGE_KEY);
    return v === "light" || v === "dark" ? v : null;
  } catch {
    return null; // storage blocked (private mode, embedded webview) — not fatal
  }
}

export function applyTheme(theme: Theme) {
  document.documentElement.setAttribute("data-theme", theme);
}

type ThemeContextValue = {
  theme: Theme;
  /** True when we are mirroring the OS rather than an explicit choice. */
  followsSystem: boolean;
  setTheme: (theme: Theme) => void;
  toggle: () => void;
  /** Drop the override and go back to following the OS. */
  useSystem: () => void;
};

const ThemeContext = createContext<ThemeContextValue | null>(null);

export function ThemeProvider({ children }: { children: React.ReactNode }) {
  const [theme, setThemeState] = useState<Theme>(() => storedTheme() ?? systemTheme());
  const [followsSystem, setFollowsSystem] = useState(() => storedTheme() === null);

  useEffect(() => {
    applyTheme(theme);
  }, [theme]);

  // Only while we are following the OS: track it live, so a scheduled
  // sunset switch reaches a console that has been open all day.
  useEffect(() => {
    if (!followsSystem) return;
    const mq = window.matchMedia?.("(prefers-color-scheme: light)");
    if (!mq) return;
    const onChange = () => setThemeState(mq.matches ? "light" : "dark");
    onChange();
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, [followsSystem]);

  const setTheme = useCallback((next: Theme) => {
    setThemeState(next);
    setFollowsSystem(false);
    try {
      localStorage.setItem(THEME_STORAGE_KEY, next);
    } catch {
      /* storage blocked — the choice still holds for this session */
    }
  }, []);

  const useSystem = useCallback(() => {
    try {
      localStorage.removeItem(THEME_STORAGE_KEY);
    } catch {
      /* ignore */
    }
    setFollowsSystem(true);
  }, []);

  const toggle = useCallback(
    () => setTheme(theme === "dark" ? "light" : "dark"),
    [theme, setTheme],
  );

  return (
    <ThemeContext.Provider value={{ theme, followsSystem, setTheme, toggle, useSystem }}>
      {children}
    </ThemeContext.Provider>
  );
}

export function useTheme(): ThemeContextValue {
  const ctx = useContext(ThemeContext);
  if (!ctx) throw new Error("useTheme must be used inside <ThemeProvider>");
  return ctx;
}

/** Read a palette variable as a usable CSS colour.
 *
 * Canvas-drawn things (Leaflet paths, div icons) cannot use Tailwind classes,
 * so they ask the stylesheet directly rather than keeping a second copy of the
 * palette in TypeScript that would drift the first time a hue is adjusted.
 */
export function cssColor(name: string, alpha = 1): string {
  const channels = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  if (!channels) return "#888888";
  return alpha === 1 ? `rgb(${channels})` : `rgb(${channels} / ${alpha})`;
}
