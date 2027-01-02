/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      colors: {
        ink: {
          950: '#101114',
          900: '#191b20',
          800: '#23262d',
          700: '#30343c',
          600: '#41454e',
        },
        accent: '#ff9559',
        mint: '#51d8a2',
        coral: '#ff7b7e',
        gold: '#f1bf65',
        peri: '#acb9ff',
        mute: '#b1b6c1',
        dim: '#939aa8',
      },
      borderColor: {
        hair: 'rgba(229,234,248,0.09)',
        hair2: 'rgba(229,234,248,0.17)',
      },
      fontFamily: {
        sans: ['Inter', 'ui-sans-serif', 'system-ui', 'sans-serif'],
        // Numbers are set in the same face as everything else, just tabular.
        mono: ['Inter', 'ui-sans-serif', 'system-ui', 'sans-serif'],
      },
      borderRadius: {
        xl2: '1rem',
      },
      boxShadow: {
        lift: '0 16px 48px -16px rgba(0,0,0,0.7)',
        glow: '0 0 0 1px rgba(255,255,255,0.14)',
      },
      keyframes: {
        shimmer: { '100%': { transform: 'translateX(100%)' } },
        ping2: { '0%': { transform: 'scale(1)', opacity: '0.7' }, '100%': { transform: 'scale(2.6)', opacity: '0' } },
        drift: {
          '0%,100%': { transform: 'translate(0,0) scale(1)' },
          '50%': { transform: 'translate(6%,-4%) scale(1.08)' },
        },
      },
      animation: {
        shimmer: 'shimmer 1.6s infinite',
        ping2: 'ping2 1.8s cubic-bezier(0,0,0.2,1) infinite',
        drift: 'drift 9s ease-in-out infinite',
      },
    },
  },
  plugins: [],
}
