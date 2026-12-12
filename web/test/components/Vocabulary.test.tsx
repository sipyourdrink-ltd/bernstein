// @vitest-environment happy-dom
import { cleanup, render, waitFor } from '@testing-library/react';
import { expect, it } from 'vitest';
import Vocabulary from '@/routes/Vocabulary';

it('updates HSL and hex labels in place when the root theme changes', async () => {
  const root = document.documentElement;
  const style = document.createElement('style');
  style.textContent = `
    :root { --accent: 16.3 60% 37.3%; --syd-accent-text: #984526; --radius: 6px; }
    .dark { --accent: 15.7 59.4% 63.3%; }
    :root[data-theme="dark"] { --syd-accent-text: #D9876A; }
  `;
  document.head.append(style);
  try {
    const { container } = render(<Vocabulary />);
    const labels = () => Array.from(container.querySelectorAll('[data-token] code:last-child'), el => el.textContent);
    const light = ['16.3 60% 37.3%', '6px', '#984526'];
    expect(labels()).toEqual(light);

    root.classList.add('dark');
    await waitFor(() => expect(labels()).toEqual(['15.7 59.4% 63.3%', '6px', '#984526']));
    root.dataset.theme = 'dark';
    await waitFor(() => expect(labels()).toEqual(['15.7 59.4% 63.3%', '6px', '#D9876A']));
    root.classList.remove('dark');
    root.dataset.theme = 'light';
    await waitFor(() => expect(labels()).toEqual(light));
  } finally {
    cleanup();
    style.remove();
    root.classList.remove('dark');
    delete root.dataset.theme;
  }
});
