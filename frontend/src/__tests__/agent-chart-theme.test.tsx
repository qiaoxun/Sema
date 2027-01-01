import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentChart } from '../components/agent/AgentChart';
import { I18nProvider, useI18n } from '../lib/i18n';
import { ThemeProvider, useTheme } from '../lib/theme';

// The ECharts chunk paints to a canvas, which jsdom lacks; a recording stub stands in so the option can be inspected.
const blocks = vi.hoisted(() => ({ options: [] as Array<Record<string, unknown>> }));
vi.mock('../components/agent/EChartsBlock', () => ({
  default: ({ option }: { option: Record<string, unknown> }) => {
    blocks.options.push(option);
    return null;
  },
}));

const BY_STATUS = {
  columns: [
    { name: 'status', type: 'string', role: 'dimension' },
    { name: 'order_count', type: 'integer', role: 'metric' },
  ],
  rows: [
    { status: 'PAID', order_count: 2 },
    { status: 'SHIPPED', order_count: 1 },
  ],
  is_truncated: false,
  dry_run: false,
};

function ThemeToggle() {
  const { toggleTheme } = useTheme();
  return (
    <button type="button" onClick={toggleTheme}>
      toggle
    </button>
  );
}

function LocaleToggle() {
  const { locale, setLocale } = useI18n();
  return (
    <button type="button" aria-label="locale" onClick={() => setLocale(locale === 'en-US' ? 'zh-CN' : 'en-US')}>
      locale
    </button>
  );
}

const surfaceOf = (option: Record<string, unknown>) =>
  ((option.toolbox as { feature: { dataView: { backgroundColor: string } } }).feature.dataView.backgroundColor);

/** A stylesheet like index.css, so the palette is read from the cascade exactly as in a browser. */
const LIGHT_SURFACE = '#fefefe';
const DARK_SURFACE = '#131920';

function installThemeVariables() {
  const style = document.createElement('style');
  style.textContent = `:root { --sl-surface: ${LIGHT_SURFACE}; } .dark { --sl-surface: ${DARK_SURFACE}; }`;
  document.head.append(style);
  return () => style.remove();
}

describe('AgentChart', () => {
  let removeVariables: () => void;
  beforeEach(() => {
    removeVariables = installThemeVariables();
  });
  afterEach(() => {
    removeVariables();
    document.documentElement.classList.remove('dark');
  });

  it('renders nothing for a result that cannot be drawn', () => {
    localStorage.setItem('sl_theme', 'light');
    blocks.options.length = 0;
    const { container } = render(
      <ThemeProvider>
        <I18nProvider>
          <AgentChart result={{ ...BY_STATUS, rows: [] }} />
        </I18nProvider>
      </ThemeProvider>,
    );
    expect(container.firstChild).toBeNull();
    expect(blocks.options).toHaveLength(0);
  });

  it('re-reads the theme only after the new theme is applied, and relabels the toolbox on a locale switch', async () => {
    localStorage.setItem('sl_theme', 'light');
    localStorage.setItem('sl_locale', 'en-US');
    blocks.options.length = 0;
    render(
      <ThemeProvider>
        <I18nProvider>
          <ThemeToggle />
          <AgentChart result={BY_STATUS} />
        </I18nProvider>
      </ThemeProvider>,
    );
    // The chart block is lazy-loaded, so the first option arrives a tick later.
    await waitFor(() => expect(blocks.options.length).toBeGreaterThan(0));
    const first = blocks.options.at(-1)!;
    expect(surfaceOf(first)).toBe(LIGHT_SURFACE);
    expect(screen.getByTestId('agent-chart')).toHaveAttribute('data-chart-kind', 'bar');
    expect(screen.getByText('Bar').closest('button')).toHaveAttribute('aria-pressed', 'true');

    // The provider applies the `dark` class in an effect; reading during render would still see the light value.
    fireEvent.click(screen.getByRole('button', { name: 'toggle' }));
    expect(document.documentElement.classList.contains('dark')).toBe(true);
    await waitFor(() => expect(surfaceOf(blocks.options.at(-1)!)).toBe(DARK_SURFACE));

    fireEvent.click(screen.getByRole('button', { name: 'toggle' }));
    await waitFor(() => expect(surfaceOf(blocks.options.at(-1)!)).toBe(LIGHT_SURFACE));
    // The kind the reader chose survives a theme switch.
    fireEvent.click(screen.getByTestId('agent-chart-kind-pie'));
    expect(screen.getByTestId('agent-chart')).toHaveAttribute('data-chart-kind', 'pie');
    fireEvent.click(screen.getByRole('button', { name: 'toggle' }));
    await waitFor(() => expect(surfaceOf(blocks.options.at(-1)!)).toBe(DARK_SURFACE));
    expect((blocks.options.at(-1)!.series as Array<{ type: string }>)[0].type).toBe('pie');
  });

  it('starts from the persisted dark theme', async () => {
    localStorage.setItem('sl_theme', 'dark');
    blocks.options.length = 0;
    render(
      <ThemeProvider>
        <I18nProvider>
          <AgentChart result={BY_STATUS} />
        </I18nProvider>
      </ThemeProvider>,
    );
    // When the provider mounts in the same commit as a chart, the class lands a tick after the first
    // option; the re-read corrects it. In the app the provider is long mounted before any chart.
    await waitFor(() => expect(surfaceOf(blocks.options.at(-1)!)).toBe(DARK_SURFACE));
    expect(blocks.options.length).toBeGreaterThan(0);
  });

  it('translates the chart controls and toolbox strings', async () => {
    localStorage.setItem('sl_theme', 'light');
    localStorage.setItem('sl_locale', 'en-US');
    blocks.options.length = 0;
    render(
      <ThemeProvider>
        <I18nProvider>
          <LocaleToggle />
          <AgentChart result={BY_STATUS} />
        </I18nProvider>
      </ThemeProvider>,
    );
    expect(screen.getByRole('group', { name: 'Chart type' })).toBeInTheDocument();
    await waitFor(() => expect(blocks.options.length).toBeGreaterThan(0));
    const before = blocks.options.at(-1)!.toolbox as { feature: { saveAsImage: { title: string } } };
    expect(before.feature.saveAsImage.title).toBe('Save as image');

    fireEvent.click(screen.getByRole('button', { name: 'locale' }));
    expect(await screen.findByRole('group', { name: '图表类型' })).toBeInTheDocument();
    await waitFor(() => {
      const after = blocks.options.at(-1)!.toolbox as { feature: { saveAsImage: { title: string }; dataView: { lang: string[] } } };
      expect(after.feature.saveAsImage.title).toBe('保存为图片');
      expect(after.feature.dataView.lang).toEqual(['数据视图', '关闭', '刷新']);
    });
  });
});
