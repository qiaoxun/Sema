import { render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { MarkdownAnswer } from '../components/agent/MarkdownAnswer';

const ANSWER = [
  "Here's revenue broken down by customer region:",
  '',
  '| Customer region | Total Revenue (USD) | Order Count |',
  '|---|---|---|',
  '| NA | 2,500.00 | 1 |',
  '| APAC | 2,000.50 | 2 |',
  '',
  '**Details**',
  '- **Query ID:** `qry_60e296a8`',
  '  - **Metrics:** `total_revenue`',
  '',
  '```sql',
  'SELECT region, SUM(order_amount)',
  'FROM orders GROUP BY 1;',
  '```',
].join('\n');

describe('MarkdownAnswer', () => {
  it('renders a pipe table as a real table with its values verbatim', () => {
    const { container } = render(<MarkdownAnswer markdown={ANSWER} />);
    const table = screen.getByRole('table');
    expect(table.parentElement).toHaveClass('overflow-x-auto');
    expect(within(table).getAllByRole('columnheader').map((cell) => cell.textContent)).toEqual([
      'Customer region',
      'Total Revenue (USD)',
      'Order Count',
    ]);
    const rows = within(table).getAllByRole('row');
    expect(rows).toHaveLength(3);
    expect(rows[1].textContent).toBe('NA2,500.001');
    expect(rows[2].textContent).toBe('APAC2,000.502');
    expect(container.textContent).toContain("Here's revenue broken down by customer region:");
  });

  it('renders emphasis, nested lists, inline code, and fenced code', () => {
    const { container } = render(<MarkdownAnswer markdown={ANSWER} />);
    expect(screen.getAllByRole('strong').map((node) => node.textContent)).toEqual(['Details', 'Query ID:', 'Metrics:']);
    // The nested list lives inside its parent item, so the parent's text carries both.
    const items = screen.getAllByRole('listitem');
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent(/^Query ID: qry_60e296a8 Metrics: total_revenue$/);
    expect(items[1]).toHaveTextContent(/^Metrics: total_revenue$/);
    expect(within(items[0]).getByText('qry_60e296a8').tagName).toBe('CODE');
    const code = container.querySelector('pre code');
    expect(code).toHaveTextContent('SELECT region, SUM(order_amount) FROM orders GROUP BY 1;');
  });

  it('recognizes a table that follows a sentence without a blank line', () => {
    render(<MarkdownAnswer markdown={'Revenue by region:\n| Region | Revenue |\n|---|---|\n| NA | 2,500.00 |'} />);
    const rows = within(screen.getByRole('table')).getAllByRole('row');
    expect(rows.map((row) => row.textContent)).toEqual(['RegionRevenue', 'NA2,500.00']);
    expect(screen.getByText('Revenue by region:')).toBeInTheDocument();
  });

  it('shows headings, blockquotes, task lists, and horizontal rules', () => {
    const { container } = render(
      <MarkdownAnswer markdown={'## Summary\n\n> Verified\n\n- [x] done\n- [ ] pending\n\n---\n\n1. first\n2. second'} />,
    );
    expect(screen.getByRole('heading', { level: 2 })).toHaveTextContent('Summary');
    expect(container.querySelector('blockquote')).toHaveTextContent('Verified');
    const checkboxes = screen.getAllByRole('checkbox');
    expect(checkboxes).toHaveLength(2);
    expect(checkboxes[0]).toBeChecked();
    expect(checkboxes[0]).toBeDisabled();
    expect(screen.getAllByRole('list')).toHaveLength(2);
    expect(screen.getByText('second').closest('ol')).not.toBeNull();
  });

  it('never turns raw HTML into markup and shows it as text instead', () => {
    const { container } = render(
      <MarkdownAnswer markdown={'<script>alert(1)</script>\n\n<img src="https://tracker.example/p.png" alt="plot">\n\n<div onclick="steal()">box</div>'} />,
    );
    expect(container.querySelector('script')).toBeNull();
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('div[onclick]')).toBeNull();
    expect(container.textContent).toContain('<script>alert(1)</script>');
    expect(container.textContent).toContain('<div onclick="steal()">box</div>');
  });

  it('offers a Markdown image as a link instead of fetching it', () => {
    render(<MarkdownAnswer markdown={'![plot](https://tracker.example/p.png)'} />);
    expect(document.querySelector('img')).toBeNull();
    const link = screen.getByRole('link', { name: 'plot' });
    expect(link).toHaveAttribute('href', 'https://tracker.example/p.png');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  });

  it('opens links in a fresh tab without a referrer and drops script URLs', () => {
    render(<MarkdownAnswer markdown={'[site](https://example.com/a?b=1 "title") [bad](javascript:alert%281%29) <https://example.org/auto>'} />);
    const site = screen.getByRole('link', { name: 'site' });
    expect(site).toHaveAttribute('href', 'https://example.com/a?b=1');
    expect(site).toHaveAttribute('target', '_blank');
    expect(site).toHaveAttribute('rel', 'noopener noreferrer');
    // A stripped URL leaves an anchor without a target rather than a clickable script.
    const bad = screen.getByText('bad').closest('a');
    expect(bad).not.toBeNull();
    expect(bad?.getAttribute('href') ?? '').not.toMatch(/javascript:/i);
    expect(screen.getByRole('link', { name: 'https://example.org/auto' })).toHaveAttribute('href', 'https://example.org/auto');
  });

  it('keeps plain prose readable, including line breaks and characters that look like Markdown', () => {
    const { container } = render(<MarkdownAnswer markdown={'GMV is 42 (query qry_1).\nA_b and 2*3 are literal.'} />);
    expect(container.querySelector('.sl-markdown')).toHaveTextContent('GMV is 42 (query qry_1). A_b and 2*3 are literal.');
    expect(container.querySelector('em')).toBeNull();
    expect(container.querySelector('strong')).toBeNull();
  });
});
