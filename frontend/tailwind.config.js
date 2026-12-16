/** @type {import('tailwindcss').Config} */
// Visual system: `gray` is re-mapped to a cool graphite ramp, so every page that uses
// gray-950/900/800 surfaces and gray-500..100 text picks up the same look; `brand` is the
// single accent blue. Status colours stay Tailwind's red / amber / green and are always
// shown with an icon and a label, never colour alone.
export default {
  content: ['./index.html', './src/**/*.{js,ts,jsx,tsx}'],
  darkMode: 'class',
  theme: {
    extend: {
      colors: {
        gray: {
          50:  '#f4f5f7',
          100: '#e7e9ee',   // primary text
          200: '#d5dae2',
          300: '#bcc3ce',
          400: '#a1a9b6',   // secondary text
          500: '#8a93a1',   // muted text, labels
          600: '#5d6574',
          700: '#2f3542',   // strong borders, inputs
          800: '#232833',   // borders, raised fills
          900: '#151820',   // panels
          950: '#0d0f13',   // page
        },
        brand: {
          50:  '#eef6fe',
          100: '#d6e8fc',
          300: '#a9cdf8',
          400: '#7db4f5',
          500: '#4f9df0',
          600: '#338ced',
          700: '#1f74d0',
          900: '#163e6e',
        },
        sidebar: '#11141a',
      },
      fontFamily: {
        sans: ['"Inter Variable"', 'Inter', 'system-ui', '-apple-system', '"Segoe UI"', 'sans-serif'],
        mono: ['"JetBrains Mono Variable"', '"JetBrains Mono"', 'ui-monospace', 'Consolas', 'monospace'],
      },
    },
  },
  plugins: [],
}
