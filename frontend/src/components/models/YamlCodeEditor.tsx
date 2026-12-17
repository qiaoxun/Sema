import { yaml as yamlLang } from '@codemirror/lang-yaml';
import {
  lintGutter,
  linter,
  setDiagnostics,
  type Diagnostic,
} from '@codemirror/lint';
import { EditorSelection, StateEffect, StateField, type Text } from '@codemirror/state';
import { Decoration, EditorView, type DecorationSet } from '@codemirror/view';
import CodeMirror, { type ReactCodeMirrorRef } from '@uiw/react-codemirror';
import { useEffect, useMemo, useRef } from 'react';
import type { ValidationIssue } from '../../lib/api';
import { useTheme } from '../../lib/theme';
import { normalizeBundlePath } from '../../lib/yamlParser';

export interface ActiveLineTarget {
  filePath: string;
  line: number;
  seq: number;
}

interface YamlCodeEditorProps {
  filePath: string;
  value: string;
  onChange: (nextValue: string) => void;
  issues: ValidationIssue[];
  activeLine?: ActiveLineTarget | null;
  readOnly?: boolean;
}

const setHighlightedLineEffect = StateEffect.define<number | null>();

const highlightedLineField = StateField.define<DecorationSet>({
  create() {
    return Decoration.none;
  },
  update(decorations, tr) {
    let next = decorations.map(tr.changes);
    for (const effect of tr.effects) {
      if (effect.is(setHighlightedLineEffect)) {
        if (effect.value === null) {
          next = Decoration.none;
        } else {
          const lineNum = Math.max(1, Math.min(tr.state.doc.lines, effect.value));
          const line = tr.state.doc.line(lineNum);
          next = Decoration.set([
            Decoration.line({
              attributes: {
                class: 'bg-[var(--sl-amber-soft)] outline outline-1 outline-[var(--sl-amber)]/40',
              },
            }).range(line.from),
          ]);
        }
      }
    }
    return next;
  },
  provide: (field) => EditorView.decorations.from(field),
});

function issueMatchesFile(issue: ValidationIssue, filePath: string): boolean {
  const normFile = normalizeBundlePath(filePath);
  if (!issue.file_path) {
    return normFile === 'domain.yaml';
  }
  return normalizeBundlePath(issue.file_path) === normFile;
}

function buildDiagnosticsForDoc(
  doc: Text,
  filePath: string,
  issues: ValidationIssue[],
): Diagnostic[] {
  const diagnostics: Diagnostic[] = [];
  for (const issue of issues) {
    if (!issueMatchesFile(issue, filePath)) continue;
    const rawLine = typeof issue.line === 'number' && issue.line >= 1 ? issue.line : 1;
    const clampedLine = Math.max(1, Math.min(doc.lines, rawLine));
    const lineInfo = doc.line(clampedLine);
    const remediation = issue.remediation ? ` — ${issue.remediation}` : '';
    diagnostics.push({
      from: lineInfo.from,
      to: Math.max(lineInfo.from, lineInfo.to),
      severity: issue.severity === 'WARN' ? 'warning' : 'error',
      source: issue.rule_id,
      message: `[${issue.rule_id}] ${issue.message}${remediation}`,
    });
  }
  return diagnostics;
}

export function YamlCodeEditor({
  filePath,
  value,
  onChange,
  issues,
  activeLine,
  readOnly = false,
}: YamlCodeEditorProps) {
  const { theme } = useTheme();
  const editorRef = useRef<ReactCodeMirrorRef>(null);
  const issuesRef = useRef<ValidationIssue[]>(issues);
  const filePathRef = useRef<string>(filePath);

  issuesRef.current = issues;
  filePathRef.current = filePath;

  const extensions = useMemo(
    () => [
      yamlLang(),
      lintGutter(),
      linter((view) =>
        buildDiagnosticsForDoc(view.state.doc, filePathRef.current, issuesRef.current),
      ),
      highlightedLineField,
      EditorView.lineWrapping,
      EditorView.theme({
        '&': {
          fontSize: '12.5px',
          fontFamily:
            '"JetBrains Mono", "SFMono-Regular", Menlo, Monaco, Consolas, monospace',
        },
        '.cm-gutters': {
          borderRight: '1px solid var(--sl-border)',
        },
      }),
    ],
    [],
  );

  // Sync FR-203 validation diagnostics onto CodeMirror immediately
  useEffect(() => {
    const view = editorRef.current?.view;
    if (!view) return;
    const diags = buildDiagnosticsForDoc(view.state.doc, filePath, issues);
    view.dispatch(setDiagnostics(view.state, diags));
  }, [filePath, issues, value]);

  // Jump to and highlight clicked diagnostic line
  useEffect(() => {
    const view = editorRef.current?.view;
    if (!view) return;

    if (!activeLine || normalizeBundlePath(activeLine.filePath) !== normalizeBundlePath(filePath)) {
      view.dispatch({
        effects: setHighlightedLineEffect.of(null),
      });
      return;
    }

    const targetLine = Math.max(1, Math.min(view.state.doc.lines, activeLine.line));
    const lineInfo = view.state.doc.line(targetLine);
    try {
      view.dispatch({
        selection: EditorSelection.cursor(lineInfo.from),
        effects: [
          setHighlightedLineEffect.of(targetLine),
          EditorView.scrollIntoView(lineInfo.from, { y: 'center' }),
        ],
      });
      view.focus();
    } catch {
      // Ignore layout measurement issues in headless jsdom environments
    }
  }, [activeLine, filePath]);

  const highlightedLineNumber =
    activeLine && normalizeBundlePath(activeLine.filePath) === normalizeBundlePath(filePath)
      ? activeLine.line
      : undefined;

  return (
    <div
      data-testid="yaml-code-editor"
      data-active-file={filePath}
      data-active-line={highlightedLineNumber}
      className="h-full w-full overflow-hidden rounded-b-lg border-t border-[var(--sl-border)] bg-[var(--sl-surface)]"
    >
      <CodeMirror
        ref={editorRef}
        value={value}
        height="100%"
        minHeight="420px"
        maxHeight="640px"
        theme={theme === 'dark' ? 'dark' : 'light'}
        readOnly={readOnly}
        extensions={extensions}
        onChange={(next) => onChange(next)}
        basicSetup={{
          lineNumbers: true,
          foldGutter: true,
          highlightActiveLine: true,
          bracketMatching: true,
          indentOnInput: true,
          autocompletion: false,
        }}
      />
    </div>
  );
}
