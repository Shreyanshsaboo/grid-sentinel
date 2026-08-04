/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        ink: { 900: "#0a0e14", 800: "#111721", 700: "#18202d", 600: "#212b3b", 500: "#2e3a4d" },
        edge: "#2a3547",
        dim: "#7d8ba3",
        text: "#dde5f2",
        critical: "#ff4d4d",
        high: "#ff8a3d",
        medium: "#ffc247",
        low: "#5eb0ff",
        good: "#38d39f",
      },
      fontFamily: {
        mono: ["ui-monospace", "SFMono-Regular", "Menlo", "monospace"],
      },
    },
  },
  plugins: [],
};
