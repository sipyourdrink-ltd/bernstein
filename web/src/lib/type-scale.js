// Dashboard type steps on the studio ladder (STYLE-GUIDE 3, --syd-size-* in
// syd-tokens.css): 12 caption, 14 small, 16 body, 20 proof-long, 24 proof,
// 30 header-line. Nothing is smaller than 12px. `log` keeps an 18px line so a
// row stays exactly LOG_LINE_HEIGHT (components/logs/types.ts).
export const typeScale = {
  meta: ['12px', { lineHeight: '1.25', letterSpacing: '0.06em' }],
  log: ['12px', { lineHeight: '1.5' }],
  body: ['14px', { lineHeight: '1.4' }],
  'body-md': ['14px', { lineHeight: '1.35', fontWeight: '500' }],
  h3: ['16px', { lineHeight: '1.3', fontWeight: '600' }],
  h2: ['20px', { lineHeight: '1.2', fontWeight: '600', letterSpacing: '-0.015em' }],
  h1: ['30px', { lineHeight: '1.15', fontWeight: '500', letterSpacing: '-0.02em' }],
  'stat-md': ['20px', { lineHeight: '1.15', fontWeight: '500' }],
  'stat-lg': ['24px', { lineHeight: '1.1', fontWeight: '500' }],
};

export const typeScaleNames = Object.keys(typeScale);
