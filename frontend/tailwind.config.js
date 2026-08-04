/** @type {import('tailwindcss').Config} */

/* Every colour is a CSS variable holding bare RGB channels ("10 14 20"), so the
   whole palette can be swapped by flipping one attribute on <html> — see
   index.css. The `<alpha-value>` placeholder is what keeps Tailwind's opacity
   modifiers (bg-critical/15, text-text/90) working through the indirection. */
const c = (name) => `rgb(var(${name}) / <alpha-value>)`;

export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        ink: {
          900: c("--c-ink-900"),
          800: c("--c-ink-800"),
          700: c("--c-ink-700"),
          600: c("--c-ink-600"),
          500: c("--c-ink-500"),
        },
        edge: c("--c-edge"),
        dim: c("--c-dim"),
        text: c("--c-text"),
        muted: c("--c-muted"),
        critical: c("--c-critical"),
        high: c("--c-high"),
        medium: c("--c-medium"),
        low: c("--c-low"),
        good: c("--c-good"),
      },
      fontFamily: {
        mono: ["ui-monospace", "SFMono-Regular", "Menlo", "monospace"],
      },
    },
  },
  plugins: [],
};
