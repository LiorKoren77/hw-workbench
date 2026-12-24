export interface ParamProperty {
  type?: string;
  enum?: string[];
  default?: unknown;
  description?: string;
}

export interface ParamsSchema {
  properties?: Record<string, ParamProperty>;
  required?: string[];
}

export interface ToolInfo {
  tool_id: string;
  display_name: string;
  capability: "simulator" | "linter" | "formal" | "synthesis" | "generator";
  params_schema?: ParamsSchema;
}

export interface Diagnostic {
  severity: "info" | "warning" | "error";
  file?: string | null;
  line?: number | null;
  message: string;
}

export interface ToolRunResult {
  run_id: string;
  tool_id: string;
  capability: string;
  status: "running" | "passed" | "failed";
  summary: string;
  diagnostics: Diagnostic[];
  artifacts: Record<string, string>;
}

export type RunStreamEvent =
  | { type: "log"; line: string }
  | { type: "result"; data: ToolRunResult };
