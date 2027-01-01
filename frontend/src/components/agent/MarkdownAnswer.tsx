import { memo } from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import './MarkdownAnswer.css';

/**
 * Element overrides for react-markdown, which escapes raw HTML and sanitizes URLs by default.
 * Result text originates in the warehouse, so nothing here may turn it into markup or a request.
 */
const COMPONENTS: Components = {
  a: ({ node: _node, href, children }) => (
    <a href={href} target="_blank" rel="noopener noreferrer">
      {children}
    </a>
  ),
  // Images would make the browser fetch third-party content; show the link instead.
  img: ({ node: _node, src, alt }) => (
    <a href={typeof src === 'string' ? src : undefined} target="_blank" rel="noopener noreferrer">
      {alt || (typeof src === 'string' ? src : '')}
    </a>
  ),
  table: ({ node: _node, children }) => (
    <div className="overflow-x-auto">
      <table>{children}</table>
    </div>
  ),
};

/** Renders an agent answer as GitHub-flavored Markdown. The text is shown verbatim where it is not Markdown. */
export const MarkdownAnswer = memo(function MarkdownAnswer({ markdown }: { markdown: string }) {
  return (
    <div className="sl-markdown">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={COMPONENTS}>
        {markdown}
      </ReactMarkdown>
    </div>
  );
});
