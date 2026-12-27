/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      fontFamily: { mono: ['var(--mono)'] },
      colors: { accent: 'var(--mint)', line: 'var(--line)', muted: 'var(--muted)' },
    },
  },
  plugins: [],
}
