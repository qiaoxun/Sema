import type {
  AgentLlmUsage,
  AgentRunEvent,
  AgentRunFinishedEvent,
  AgentRunStatus,
  AgentToolCallEvent,
  AgentToolError,
  AgentToolResultEvent,
  AgentTurn,
  GovernanceStatus,
} from '../../lib/agentApi';
import type { ExecuteExploratoryQueryResponse, ExecuteSemanticQueryResponse } from '../../lib/api';

export type LastExecution =
  | { kind: 'governed'; result: ExecuteSemanticQueryResponse }
  | { kind: 'exploratory'; result: ExecuteExploratoryQueryResponse };

export interface TraceRow {
  key: string;
  turn: number;
  call: AgentToolCallEvent;
  result: AgentToolResultEvent | null;
}

/** One question and its answer, rendered the same way whether stored or still streaming. */
export interface TurnView {
  key: string;
  question: string;
  answer: string | null;
  governance: GovernanceStatus;
  /** null while the run is still streaming. */
  status: AgentRunStatus | null;
  error: AgentToolError | null;
  traceRows: TraceRow[];
  llmTurns: number | null;
  usage: AgentLlmUsage | null;
  durationMs: number | null;
  lastExecution: LastExecution | null;
  running: boolean;
  /** The run finished but the server could not save it as a turn. */
  notSaved: boolean;
}

function asExecutionResult(row: TraceRow): LastExecution | null {
  const result = row.result;
  if (!result || result.status !== 'success' || !result.result) return null;
  if (result.tool === 'execute_semantic_query') {
    return { kind: 'governed', result: result.result as unknown as ExecuteSemanticQueryResponse };
  }
  if (result.tool === 'execute_exploratory_query') {
    return { kind: 'exploratory', result: result.result as unknown as ExecuteExploratoryQueryResponse };
  }
  return null;
}

function lastExecutionOf(rows: TraceRow[]): LastExecution | null {
  let found: LastExecution | null = null;
  for (const row of rows) {
    const candidate = asExecutionResult(row);
    if (candidate) found = candidate;
  }
  return found;
}

export function traceRowsFromEvents(events: AgentRunEvent[]): TraceRow[] {
  const rows: TraceRow[] = [];
  for (const event of events) {
    if (event.event === 'tool_call') {
      rows.push({ key: event.call_id, turn: event.turn, call: event, result: null });
    } else if (event.event === 'tool_result') {
      const row = rows.find((item) => item.key === event.call_id);
      if (row) {
        row.result = event;
      } else {
        rows.push({
          key: event.call_id,
          turn: event.turn,
          call: { event: 'tool_call', turn: event.turn, call_id: event.call_id, tool: event.tool, arguments: {} },
          result: event,
        });
      }
    }
  }
  return rows;
}

/** A stored turn carries no events, so its tool calls are replayed into trace rows (results included). */
export function storedTurnView(turn: AgentTurn): TurnView {
  const traceRows: TraceRow[] = turn.tool_calls.map((call, index) => {
    const callId = `${turn.id}:${index}`;
    return {
      key: callId,
      turn: call.turn,
      call: { event: 'tool_call', turn: call.turn, call_id: callId, tool: call.tool, arguments: call.arguments },
      result: {
        event: 'tool_result',
        turn: call.turn,
        call_id: callId,
        tool: call.tool,
        status: call.status,
        duration_ms: call.duration_ms,
        error_code: call.error_code,
        result: call.result,
        llm_rows_shown: null,
      },
    };
  });
  return {
    key: turn.id,
    question: turn.question,
    answer: turn.answer,
    governance: turn.governance_status,
    status: turn.status,
    error: turn.error,
    traceRows,
    llmTurns: turn.tool_calls.reduce((max, call) => Math.max(max, call.turn), 0),
    usage: turn.usage,
    durationMs: turn.duration_ms,
    lastExecution: lastExecutionOf(traceRows),
    running: false,
    notSaved: false,
  };
}

export function liveTurnView(
  question: string,
  events: AgentRunEvent[],
  finished: AgentRunFinishedEvent | null,
): TurnView {
  const answerEvent = [...events].reverse().find((event) => event.event === 'answer');
  const traceRows = traceRowsFromEvents(events);
  return {
    key: 'live',
    question,
    answer: answerEvent && answerEvent.event === 'answer' ? answerEvent.text : null,
    governance: finished?.governance_status ?? (answerEvent && answerEvent.event === 'answer' ? answerEvent.governance_status : 'none'),
    status: finished?.status ?? null,
    error: finished?.error ?? null,
    traceRows,
    llmTurns: finished?.turns ?? null,
    usage: finished?.usage ?? null,
    durationMs: finished?.duration_ms ?? null,
    lastExecution: lastExecutionOf(traceRows),
    running: finished === null,
    notSaved: finished !== null && finished.conversation_id !== null && finished.conversation_seq === null,
  };
}
